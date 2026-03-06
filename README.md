<file name=config.json path=/Users/c/Downloads/loungeprinter_v2/config.json>{
  "printer": {
    "ip": "192.168.1.100",
    "port": 9100,
    "image_width_px": 384
  },
  "discovery": {
    "enabled": true,
    "port": 9100,
    "connect_timeout_ms": 250,
    "max_workers": 128,
    "rescan_cooldown_seconds": 30
  },
  "limits": {
    "max_queue_size": 20,
    "max_prints_per_minute": 10
  }
}
</file>

<file name=app.py path=/Users/c/Downloads/loungeprinter_v2/app.py>import os, json, time, sqlite3, socket, hashlib, threading, queue
import ipaddress
import concurrent.futures

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(APP_DIR, "config.json")
with open(CFG_PATH, "r", encoding="utf-8") as f:
    CFG = json.load(f)

PRINTER_PORT = int(CFG["printer"]["port"])
IMAGE_WIDTH_PX = int(CFG["printer"]["image_width_px"])

DISC = CFG.get("discovery", {})
DISC_ENABLED = bool(DISC.get("enabled", True))
DISC_PORT = int(DISC.get("port", PRINTER_PORT))
DISC_TIMEOUT = float(DISC.get("connect_timeout_ms", 250)) / 1000.0
DISC_MAX_WORKERS = int(DISC.get("max_workers", 128))
DISC_COOLDOWN = int(DISC.get("rescan_cooldown_seconds", 30))

STATE = {
    "queue": [],
    "paused": False,
    "peak_mode": False,
    "last_error": None,
    "last_discovery_ts": None,
    "last_discovery_found": None,
    "last_discovery_error": None
}

# ---------- Diagnostics helpers ----------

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

def _get_printer_ip() -> str:
    return CFG.get("printer", {}).get("ip", "")

def _set_printer_ip(new_ip: str):
    CFG.setdefault("printer", {})["ip"] = new_ip
    cfg_path = os.path.join(APP_DIR, "config.json")
    tmp_path = cfg_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(CFG, f, indent=2)
    os.replace(tmp_path, cfg_path)

def _local_ipv4() -> str | None:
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

def discover_printer_ip(force: bool = False) -> str | None:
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

    # Default /24. If you're on 192.168.68.x (common guest/mesh), prefer /22.
    prefix = 24
    if ip.startswith("192.168.68."):
        prefix = 22

    hosts = [h for h in _iter_subnet_hosts(ip, prefix) if h != ip]

    found = None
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

# ---------- Job worker ----------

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
        # Attempt discovery once when the configured IP fails
        found = discover_printer_ip(force=True)
        if not found:
            raise
        _set_printer_ip(found)
        _try_send(found)
</file>

<file name=templates/diag.html path=/Users/c/Downloads/loungeprinter_v2/templates/diag.html>...  
<div class="card">
  <h2>Printer</h2>
  <div><b>Target:</b> {{ d.printer.ip }}</div>
  <div><b>Reachable:</b> {{ "Yes" if d.printer.reachable else "No" }}</div>
  <div style="margin-top:10px;"><b>Discovery:</b> {{ "ON" if d.printer.discovery.enabled else "OFF" }}</div>
  <div class="hint">Port {{ d.printer.discovery.port }}, timeout {{ d.printer.discovery.timeout_ms }}ms</div>
  <div class="hint">Cooldown {{ d.printer.discovery.cooldown_seconds }}s · Workers {{ d.printer.discovery.max_workers }}</div>
  {% if d.printer.discovery.last_found %}
    <div style="margin-top:8px;"><b>Last Found:</b> {{ d.printer.discovery.last_found }}</div>
  {% endif %}
  {% if d.printer.discovery.last_error %}
    <div style="margin-top:8px;"><b>Discovery Error:</b></div>
    <pre style="white-space:pre-wrap; margin:0;">{{ d.printer.discovery.last_error }}</pre>
  {% endif %}
</div>
...  
</file>
