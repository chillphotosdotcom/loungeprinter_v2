import os, json, time, sqlite3, socket, hashlib, threading, queue
import ipaddress
import concurrent.futures
from datetime import datetime, time as dtime
from typing import Dict, List, Tuple, Optional
from flask import Flask, request, redirect, url_for, jsonify, render_template
from PIL import Image, ImageOps, ImageEnhance

APP_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(APP_DIR, "uploads")
DB_PATH = os.path.join(APP_DIR, "jobs.db")

os.makedirs(UPLOAD_DIR, exist_ok=True)

# ---------- Load config ----------
with open(os.path.join(APP_DIR, "config.json"), "r", encoding="utf-8") as f:
    CFG = json.load(f)

with open(os.path.join(APP_DIR, "prompts.json"), "r", encoding="utf-8") as f:
    PROMPTS = json.load(f)

PRINTER_PORT = int(CFG["printer"]["port"])
IMAGE_WIDTH_PX = int(CFG["printer"]["image_width_px"])

DISC = CFG.get("discovery", {})
DISC_ENABLED = bool(DISC.get("enabled", True))
DISC_PORT = int(DISC.get("port", PRINTER_PORT))
DISC_TIMEOUT = float(DISC.get("connect_timeout_ms", 250)) / 1000.0
DISC_MAX_WORKERS = int(DISC.get("max_workers", 128))
DISC_COOLDOWN = int(DISC.get("rescan_cooldown_seconds", 30))

COOLDOWN = int(CFG["limits"]["cooldown_seconds"])
QUEUE_MAX = int(CFG["limits"]["queue_max"])
NOVEL_VOL = int(CFG["limits"]["novel_volume_chars"])
NOVEL_VOL_PEAK = int(CFG["limits"]["novel_volume_chars_peak"])
BANNER_MAX_PEAK = int(CFG["limits"]["banner_max_chars_peak"])

ALLOWED = CFG["allowed_buckets"]
WEIGHTS = CFG["weights"]
ADMIN_PIN = str(CFG["admin"]["pin"])

# ---------- State ----------
JOB_Q: "queue.Queue[dict]" = queue.Queue(maxsize=QUEUE_MAX)
STATE = {
    "paused": False,
    "peak_mode": False,
    "last_by_ip": {},  # ip -> last_time
    "last_print_error": None,
    "last_print_error_ts": None,
    "last_discovery_ts": None,
    "last_discovery_found": None,
    "last_discovery_error": None
}

# ---------- SQLite for novel continuation ----------
def db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute("""
      CREATE TABLE IF NOT EXISTS novels (
        id TEXT PRIMARY KEY,
        created_at INTEGER,
        title TEXT,
        author TEXT,
        text TEXT,
        offset INTEGER
      )
    """)
    return conn

DB = db()

# ---------- Time windows ----------
def parse_hhmm(s: str) -> dtime:
    h, m = s.split(":")
    return dtime(int(h), int(m))

WINDOWS = [(w["name"], parse_hhmm(w["start"]), parse_hhmm(w["end"])) for w in CFG["time_windows"]]

def time_bucket(now: datetime) -> str:
    t = now.time()
    for name, start, end in WINDOWS:
        if start < end:
            if start <= t < end:
                return name
        else:
            # wraps past midnight
            if t >= start or t < end:
                return name
    return "bridge"

# ---------- Hidden casting (3-coin, 6 lines) ----------
def cast_pattern(seed_str: str) -> Tuple[int, int, int]:
    seed = hashlib.sha256(seed_str.encode("utf-8")).digest()
    counter = 0
    lines = []
    changing = 0
    for _ in range(6):
        s = 0
        for _ in range(3):
            counter += 1
            h = hashlib.sha256(seed + counter.to_bytes(4, "big")).digest()
            coin = h[0] & 1
            s += 3 if coin == 1 else 2
        lines.append(s)  # 6/7/8/9
        if s in (6, 9):
            changing += 1
    bits = [1 if v in (7, 9) else 0 for v in lines]  # yang=1, yin=0
    pid = sum((b << i) for i, b in enumerate(bits))
    yin_count = bits.count(0)
    return pid, yin_count, changing

def weighted_choice(seed: str, items: Dict[str, int]) -> str:
    h = hashlib.sha256(seed.encode("utf-8")).digest()
    total = max(1, sum(items.values()))
    r = int.from_bytes(h[:4], "big") % total
    acc = 0
    for k, w in items.items():
        acc += w
        if r < acc:
            return k
    return list(items.keys())[0]

def filter_prompts(bucket: str, tag: str) -> List[str]:
    out = []
    for entry in PROMPTS.get(bucket, []):
        tags = entry.get("tags", ["all"])
        if "all" in tags or tag in tags:
            out.append(entry["text"].strip())
    return out

def pick_prompt(seed: str, bucket: str, tag: str) -> str:
    arr = filter_prompts(bucket, tag)
    if not arr:
        arr = [e["text"].strip() for e in PROMPTS.get(bucket, [])] or [f"✨ {bucket} ✨\n"]
    h = hashlib.sha256(seed.encode("utf-8")).digest()
    idx = int.from_bytes(h[:4], "big") % len(arr)
    return arr[idx]

def render_house_output(seed_str: str) -> str:
    now = datetime.now()
    tag = time_bucket(now)
    allowed = ALLOWED.get(tag, ALLOWED["bridge"])
    weights = WEIGHTS.get(tag, WEIGHTS["bridge"])

    pid, yin, change = cast_pattern(seed_str)

    allowed_weights = {k: weights.get(k, 0) for k in allowed}
    bucket = weighted_choice(f"{seed_str}|{pid}|bucket", allowed_weights)

    divider = "────────────"
    main = pick_prompt(f"{seed_str}|{pid}|A", bucket, tag)

    if change == 0:
        return main
    if change <= 2:
        status_bucket = "STATUS" if "STATUS" in allowed else bucket
        second = pick_prompt(f"{seed_str}|{pid}|B", status_bucket, tag)
        return f"{main}\n\n{divider}\n{second}"
    if change <= 4:
        presence_bucket = "PRESENCE" if "PRESENCE" in allowed else "OBSERVATION"
        second = pick_prompt(f"{seed_str}|{pid}|B", presence_bucket, tag)
        return f"{main}\n\n{divider}\n{second}"
    b2 = "STATUS" if "STATUS" in allowed else "NOTICE"
    b3 = "PRESENCE" if "PRESENCE" in allowed else "OBSERVATION"
    s2 = pick_prompt(f"{seed_str}|{pid}|B", b2, tag)
    s3 = pick_prompt(f"{seed_str}|{pid}|C", b3, tag)
    return f"{main}\n\n{divider}\n{s2}\n\n{divider}\n{s3}"

# ---------- ESC/POS raw TCP ----------
ESC = b"\x1b"
GS  = b"\x1d"

def esc_init(): return ESC + b"@"
def esc_cut():  return GS + b"V" + b"A" + b"\x00"
def esc_font_b(): return ESC + b"M" + b"\x01"
def esc_font_a(): return ESC + b"M" + b"\x00"

def _get_printer_ip() -> str:
    return CFG.get("printer", {}).get("ip", "")

def _set_printer_ip(new_ip: str):
    CFG.setdefault("printer", {})["ip"] = new_ip
    cfg_path = os.path.join(APP_DIR, "config.json")
    tmp_path = cfg_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(CFG, f, indent=2)
    os.replace(tmp_path, cfg_path)

def _local_ipv4() -> Optional[str]:
    # outbound interface IP trick (does not send packets)
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return None

def _iter_subnet_hosts(ip: str, prefix: int):
    net = ipaddress.ip_network(f"{ip}/{prefix}", strict=False)
    for host in net.hosts():
        yield str(host)

def _can_connect(host: str, port: int, timeout: float) -> bool:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect((host, port))
        s.close()
        return True
    except Exception:
        return False

def discover_printer_ip(force: bool = False) -> Optional[str]:
    if not DISC_ENABLED:
        return None

    now = time.time()
    last_ts = STATE.get("last_discovery_ts")
    if (not force) and last_ts and (now - float(last_ts) < DISC_COOLDOWN):
        return STATE.get("last_discovery_found")

    STATE["last_discovery_ts"] = now
    STATE["last_discovery_error"] = None

    ip = _local_ipv4()
    if not ip:
        STATE["last_discovery_error"] = "Could not determine local IPv4"
        return None

    # Default /24. If on 192.168.68.x (common guest/mesh), prefer /22.
    prefix = 24
    if ip.startswith("192.168.68."):
        prefix = 22

    hosts = [h for h in _iter_subnet_hosts(ip, prefix) if h != ip]

    found: Optional[str] = None
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=DISC_MAX_WORKERS) as ex:
            futs = {ex.submit(_can_connect, h, DISC_PORT, DISC_TIMEOUT): h for h in hosts}
            for fut in concurrent.futures.as_completed(futs):
                h = futs[fut]
                if fut.result():
                    found = h
                    break
    except Exception as e:
        STATE["last_discovery_error"] = str(e)
        return None

    STATE["last_discovery_found"] = found
    return found

def send(payload: bytes):
    ip = _get_printer_ip()
    if not ip:
        raise RuntimeError("Printer IP not set in config.json")

    def _try_send(target_ip: str):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(6)
        s.connect((target_ip, PRINTER_PORT))
        s.sendall(payload)
        s.close()

    try:
        _try_send(ip)
        return
    except Exception:
        found = discover_printer_ip(force=True)
        if not found:
            raise
        _set_printer_ip(found)
        _try_send(found)

def raster_gsv0(img1: Image.Image) -> bytes:
    if img1.mode != "1":
        img1 = img1.convert("1")
    w, h = img1.size
    wb = (w + 7) // 8
    px = img1.load()
    data = bytearray()
    for y in range(h):
        row = bytearray(wb)
        for x in range(w):
            if px[x, y] == 0:
                row[x // 8] |= (0x80 >> (x % 8))
        data.extend(row)
    xL, xH = wb & 0xFF, (wb >> 8) & 0xFF
    yL, yH = h & 0xFF, (h >> 8) & 0xFF
    return GS + b"v0" + b"\x00" + bytes([xL, xH, yL, yH]) + data

def process_image(path: str) -> Image.Image:
    img = Image.open(path)
    img = ImageOps.exif_transpose(img)
    img = img.convert("L")
    w, h = img.size
    new_w = IMAGE_WIDTH_PX
    new_h = max(1, int(h * (new_w / w)))
    img = img.resize((new_w, new_h))
    img = ImageEnhance.Contrast(img).enhance(1.35)
    img = ImageEnhance.Sharpness(img).enhance(1.2)
    img = img.convert("1")  # Floyd-Steinberg dither
    return img

def image_to_bands(img1: Image.Image, band_h: int = 256, overlap: int = 24) -> List[Image.Image]:
    bands: List[Image.Image] = []
    w, h = img1.size
    y = 0
    while y < h:
        top = 0 if y == 0 else max(0, y - overlap)
        bottom = min(h, y + band_h)
        bands.append(img1.crop((0, top, w, bottom)))
        y += band_h
    return bands

# ---------- Diagnostics helpers ----------
def get_local_addresses() -> Dict[str, object]:
    host = socket.gethostname()
    addrs: List[str] = []
    # best-effort: resolve hostname
    try:
        _h, _a, ips = socket.gethostbyname_ex(host)
        addrs.extend([ip for ip in ips if ":" not in ip])
    except:
        pass
    # best-effort: outbound interface IP trick
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        addrs.append(s.getsockname()[0])
        s.close()
    except:
        pass
    # uniq preserve order
    seen = set()
    out = []
    for ip in addrs:
        if ip not in seen:
            seen.add(ip); out.append(ip)
    return {"hostname": host, "ipv4": out}

def printer_reachable() -> bool:
    ip = _get_printer_ip()
    if not ip:
        return False
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(1.0)
        s.connect((ip, PRINTER_PORT))
        s.close()
        return True
    except Exception:
        return False

# ---------- Job worker ----------
def worker():
    while True:
        job = JOB_Q.get()
        try:
            if STATE["paused"]:
                time.sleep(0.25)
                JOB_Q.put(job)
                continue

            jt = job["type"]
            if jt in ("one_more", "text"):
                payload = bytearray()
                payload += esc_init()
                payload += (job["text"] + "\n\n").encode("utf-8", "replace")
                payload += esc_cut()
                send(bytes(payload))

            elif jt == "image":
                img = process_image(job["path"])
                for band in image_to_bands(img, band_h=256):
                    payload = bytearray()
                    payload += esc_init()
                    payload += raster_gsv0(band)
                    send(bytes(payload))
                send(esc_cut())

            elif jt == "image_text":
                img = process_image(job["path"])
                for band in image_to_bands(img, band_h=256):
                    payload = bytearray()
                    payload += esc_init()
                    payload += raster_gsv0(band)
                    send(bytes(payload))
                payload = bytearray()
                payload += esc_init()
                payload += (job["text"] + "\n\n").encode("utf-8", "replace")
                payload += esc_cut()
                send(bytes(payload))

            elif jt == "novel_volume":
                payload = bytearray()
                payload += esc_init()
                payload += esc_font_b()
                payload += (job["text"] + "\n\n").encode("utf-8", "replace")
                payload += esc_font_a()
                payload += esc_cut()
                send(bytes(payload))

        except Exception as e:
            STATE["last_print_error"] = str(e)
            STATE["last_print_error_ts"] = int(time.time())
            print("PRINT ERROR:", e)
        finally:
            JOB_Q.task_done()

threading.Thread(target=worker, daemon=True).start()

# ---------- Web ----------
app = Flask(__name__, template_folder=os.path.join(APP_DIR, "templates"),
            static_folder=os.path.join(APP_DIR, "static"))

def client_ip() -> str:
    return request.headers.get("X-Forwarded-For", request.remote_addr) or "unknown"

def cooldown_ok(ip: str) -> bool:
    now = time.time()
    last = STATE["last_by_ip"].get(ip, 0)
    if now - last < COOLDOWN:
        return False
    STATE["last_by_ip"][ip] = now
    return True

def seed_for(ip: str) -> str:
    return f"{datetime.now().date()}|{time_bucket(datetime.now())}|{ip}|{time.time_ns()}|lounge"

def save_upload(file) -> str:
    name = f"{int(time.time()*1000)}_{file.filename}".replace("/", "_")
    path = os.path.join(UPLOAD_DIR, name)
    file.save(path)
    return path

@app.get("/")
def index():
    return render_template("index.html", q=JOB_Q.qsize(), peak=STATE["peak_mode"])

@app.get("/status")
def status():
    return jsonify({
        "queue": JOB_Q.qsize(),
        "paused": STATE["paused"],
        "peak_mode": STATE["peak_mode"],
        "printer_reachable": printer_reachable()
    })

@app.get("/diag")
def diag():
    net = get_local_addresses()
    diag_data = {
        "server": {
            "hostname": net["hostname"],
            "ipv4": net["ipv4"],
            "time": datetime.now().isoformat(timespec="seconds")
        },
        "printer": {
            "ip": _get_printer_ip(),
            "port": PRINTER_PORT,
            "reachable": printer_reachable(),
            "discovery": {
                "enabled": DISC_ENABLED,
                "port": DISC_PORT,
                "timeout_ms": int(DISC_TIMEOUT * 1000),
                "max_workers": DISC_MAX_WORKERS,
                "cooldown_seconds": DISC_COOLDOWN,
                "last_ts": STATE.get("last_discovery_ts"),
                "last_found": STATE.get("last_discovery_found"),
                "last_error": STATE.get("last_discovery_error")
            }
        },
        "app": {
            "queue": JOB_Q.qsize(),
            "paused": STATE["paused"],
            "peak_mode": STATE["peak_mode"],
            "cooldown_seconds": COOLDOWN,
            "image_width_px": IMAGE_WIDTH_PX,
            "last_print_error": STATE["last_print_error"],
            "last_print_error_ts": STATE["last_print_error_ts"]
        }
    }
    return render_template("diag.html", d=diag_data)

@app.post("/one_more")
def one_more():
    ip = client_ip()
    text = render_house_output(seed_for(ip))
    JOB_Q.put({"type":"one_more", "text": text})
    return redirect(url_for("index"))

@app.post("/print_text")
def print_text():
    ip = client_ip()
    if not cooldown_ok(ip): return redirect(url_for("index"))
    user = (request.form.get("text") or "").strip()
    if not user: return redirect(url_for("index"))

    if STATE["peak_mode"] and len(user) > BANNER_MAX_PEAK:
        user = user[:BANNER_MAX_PEAK] + "\n\n────────────\n(continued later)"

    companion = render_house_output(seed_for(ip))
    out = f"{user}\n\n────────────\n{companion}"
    JOB_Q.put({"type":"text", "text": out})
    return redirect(url_for("index"))

@app.post("/print_image")
def print_image():
    ip = client_ip()
    if not cooldown_ok(ip): return redirect(url_for("index"))
    f = request.files.get("img")
    if not f: return redirect(url_for("index"))
    path = save_upload(f)
    JOB_Q.put({"type":"image", "path": path})
    return redirect(url_for("index"))

@app.post("/print_image_text")
def print_image_text():
    ip = client_ip()
    if not cooldown_ok(ip): return redirect(url_for("index"))
    f = request.files.get("img")
    if not f: return redirect(url_for("index"))
    path = save_upload(f)
    cap = (request.form.get("text") or "").strip()
    if not cap:
        cap = render_house_output(seed_for(ip))
    JOB_Q.put({"type":"image_text", "path": path, "text": cap})
    return redirect(url_for("index"))

# ---- Novel storage/continuation ----
def novel_create(title: str, author: str, text: str) -> str:
    nid = hashlib.sha256(f"{time.time_ns()}|{title}|{author}".encode()).hexdigest()[:16]
    DB.execute("INSERT INTO novels(id,created_at,title,author,text,offset) VALUES(?,?,?,?,?,?)",
               (nid, int(time.time()), title, author, text, 0))
    DB.commit()
    return nid

def novel_next_volume(nid: str, peak: bool) -> Optional[str]:
    row = DB.execute("SELECT text, offset, title, author FROM novels WHERE id=?", (nid,)).fetchone()
    if not row: return None
    full, off, title, author = row
    limit = NOVEL_VOL_PEAK if peak else NOVEL_VOL
    chunk = full[off:off+limit]
    if not chunk: return None

    new_off = off + len(chunk)
    DB.execute("UPDATE novels SET offset=? WHERE id=?", (new_off, nid))
    DB.commit()

    header = ""
    if off == 0 and (title or author):
        header = f"{title}\n{author}\n────────────\n"

    footer = "\n\n────────────\n"
    footer += "(tap Continue for more)" if new_off < len(full) else "(end)"
    return header + chunk + footer

@app.post("/novel")
def novel():
    ip = client_ip()
    if not cooldown_ok(ip): return redirect(url_for("index"))
    title = (request.form.get("title") or "").strip()
    author = (request.form.get("author") or "").strip()
    text = (request.form.get("text") or "").strip()
    if not text: return redirect(url_for("index"))

    nid = novel_create(title, author, text)
    vol = novel_next_volume(nid, STATE["peak_mode"])
    if vol:
        JOB_Q.put({"type":"novel_volume", "text": vol})
    return redirect(url_for("index") + f"?novel_id={nid}")

@app.post("/novel_continue")
def novel_continue():
    ip = client_ip()
    if not cooldown_ok(ip): return redirect(url_for("index"))
    nid = (request.form.get("novel_id") or "").strip()
    if not nid: return redirect(url_for("index"))
    vol = novel_next_volume(nid, STATE["peak_mode"])
    if vol:
        JOB_Q.put({"type":"novel_volume", "text": vol})
    return redirect(url_for("index") + f"?novel_id={nid}")

# ---- Admin ----
@app.get("/admin")
def admin_page():
    return render_template("admin.html", state=STATE, q=JOB_Q.qsize())

@app.post("/admin")
def admin_post():
    pin = (request.form.get("pin") or "").strip()
    if pin != ADMIN_PIN:
        return redirect(url_for("admin_page"))
    action = request.form.get("action")
    if action == "pause": STATE["paused"] = True
    if action == "resume": STATE["paused"] = False
    if action == "peak_on": STATE["peak_mode"] = True
    if action == "peak_off": STATE["peak_mode"] = False
    if action == "clear":
        while not JOB_Q.empty():
            try: JOB_Q.get_nowait(); JOB_Q.task_done()
            except: break
    if action == "test":
        JOB_Q.put({"type":"text", "text":"✨ STATUS ✨\nPrinter reachable.\n\n────────────\nTrajectory: Acceptable."})
    return redirect(url_for("admin_page"))

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080, debug=False)
