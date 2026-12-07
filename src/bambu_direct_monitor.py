import ftplib
import io
import json
import os
import queue
import ssl
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

import paho.mqtt.client as mqtt

import bambu_core


PORT = 8883
USERNAME = "bblp"
PUSHALL_SECONDS = 30
CLOUD_PUSHALL_SECONDS = 300
LAN_STALE_STATUS_SECONDS = 60
STATUS_REPLY_TIMEOUT_SECONDS = 10
CONNECTION_RETRY_SECONDS = 5
CLOUD_CONNECTION_RETRY_SECONDS = 30
COUNTED_PRINT_STATES = {"RUNNING"}
PRINT_TIMER_SAVE_SECONDS = 60

LOWER_FIELD_LAYOUT = {
    "eta": {"label": "ETA", "x": 50, "y": 43, "size": 19},
    "finish": {"label": "Finish", "x": 50, "y": 53, "size": 11},
    "layer": {"label": "Layer", "x": 50, "y": 62, "size": 12},
    "job": {"label": "Print Name", "x": 50, "y": 70, "size": 10},
    "ams": {"label": "AMS", "x": 50, "y": 82, "size": 10},
    "total": {"label": "Total Print Hours", "x": 50, "y": 90, "size": 8},
}
LOWER_FIELD_ORDER = ("eta", "finish", "layer", "job", "ams", "total")

DEFAULT_CONFIG = {
    "mode": "cloud",
    "region": "us",
    "printer_name": "Bambu Printer",
    "printer_ip": "",
    "serial": "",
    "access_code": "",
    "cloud_user_id": "",
    "cloud_token": "",
    "auto_refresh_enabled": False,
    "always_on_top": True,
    "frameless": False,
    "window_width": 260,
    "window_height": 260,
    "web_enabled": False,
    "web_port": 8765,
    "ftp_publish_enabled": False,
    "ftp_host": "",
    "ftp_username": "",
    "ftp_password": "",
    "ftp_directory": "",
    "ftp_public_url": "",
    "ftp_publish_seconds": 10,
    "total_print_seconds": 0,
    "print_timer_job_key": "",
    "print_timer_job_accounted_seconds": 0,
    "layout_fields": {},
}


STATUS_LABELS = {
    "RUNNING": "Printing",
    "PAUSE": "Paused",
    "PAUSED": "Paused",
    "FINISH": "Finished",
    "FAILED": "Failed",
    "IDLE": "Idle",
    "PREPARE": "Preparing",
    "SLICING": "Slicing",
}


def app_dir():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def config_path():
    return app_dir() / "BambuDirectMonitor-config.json"


def config_ready(cfg):
    if cfg is None:
        return False
    fields = ("printer_ip", "serial", "access_code") if cfg.get("mode") == "lan" else (
        "serial", "cloud_user_id", "cloud_token"
    )
    return all(isinstance(cfg.get(key), str) and cfg[key].strip() for key in fields)


def read_config_file(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_config_file(path, cfg):
    data = json.dumps(cfg, indent=2)
    stream = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=f"{path.name}.", suffix=".tmp", delete=False
    )
    staged = Path(stream.name)
    try:
        with stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def load_config():
    path = config_path()
    backup_path = path.with_suffix(".json.bak")
    data = read_config_file(path)
    backup = read_config_file(backup_path)
    try:
        if not config_ready(data) and config_ready(backup):
            data = backup
            write_config_file(path, data)
        elif config_ready(data) and not config_ready(backup):
            write_config_file(backup_path, data)
    except OSError:
        # The readable copy can still be used if the share rejects a repair.
        pass

    cfg = dict(DEFAULT_CONFIG)
    cfg.update(data or {})
    cfg["window_width"] = as_int(cfg.get("window_width"), 260)
    cfg["window_height"] = as_int(cfg.get("window_height"), 260)
    if cfg["window_width"] >= 330 and cfg["window_height"] >= 330:
        cfg["window_width"] = 260
        cfg["window_height"] = 260
    cfg["frameless"] = bool(cfg.get("frameless", False))
    cfg["layout_fields"] = normalize_layout_fields(cfg.get("layout_fields"))
    return cfg


def save_config(cfg):
    path = config_path()
    backup_path = path.with_suffix(".json.bak")
    if config_ready(cfg):
        write_config_file(backup_path, cfg)
    elif config_ready(read_config_file(path)) or config_ready(read_config_file(backup_path)):
        return
    write_config_file(path, cfg)


def as_text(value, default="--"):
    if value is None or value == "":
        return default
    return str(value)


def as_int(value, default=0):
    try:
        return int(float(value))
    except Exception:
        return default


def as_float(value, default=0.0):
    try:
        return float(value)
    except Exception:
        return default


def clamp(value, minimum, maximum):
    return max(minimum, min(maximum, value))


def normalize_layout_fields(layout):
    incoming = layout if isinstance(layout, dict) else {}
    normalized = {}
    for key, defaults in LOWER_FIELD_LAYOUT.items():
        item = incoming.get(key) if isinstance(incoming.get(key), dict) else {}
        normalized[key] = {
            "x": clamp(as_float(item.get("x"), defaults["x"]), 5, 95),
            "y": clamp(as_float(item.get("y"), defaults["y"]), 35, 95),
            "size": clamp(as_int(item.get("size"), defaults["size"]), 6, 32),
        }
    return normalized


def format_minutes(minutes):
    mins = as_int(minutes, 0)
    if mins <= 0:
        return "--"
    hours, rem = divmod(mins, 60)
    if hours:
        return f"{hours}h {rem}m"
    return f"{rem}m"


def format_finish_time(minutes):
    mins = as_int(minutes, 0)
    if mins <= 0:
        return "--"
    finish = datetime.now() + timedelta(minutes=mins)
    return finish.strftime("%I:%M %p").lstrip("0")


def format_total_hours(seconds):
    total = max(0.0, as_float(seconds, 0.0))
    hours = total / 3600.0
    if hours >= 100:
        return f"{hours:.1f}h"
    return f"{hours:.2f}h"


def print_job_key(status):
    parts = []
    for key in ("project_id", "profile_id", "task_id", "subtask_id", "subtask_name", "gcode_file"):
        value = status.get(key)
        if value not in (None, ""):
            parts.append(f"{key}={value}")
    return "|".join(parts)


def estimate_job_elapsed_seconds(status):
    progress = as_float(status.get("mc_percent"), 0.0)
    remaining_minutes = as_int(status.get("mc_remaining_time"), 0)
    if progress <= 0 or progress >= 100 or remaining_minutes <= 0:
        return None
    return (remaining_minutes * 60.0) * (progress / (100.0 - progress))


def summarize_ams_humidity(print_status):
    ams_obj = print_status.get("ams")
    if not isinstance(ams_obj, dict):
        return "--"
    units = ams_obj.get("ams")
    if not isinstance(units, list) or not units:
        return "--"

    readings = []
    for index, unit in enumerate(units):
        if not isinstance(unit, dict):
            continue
        unit_id = as_text(unit.get("id"), str(index))
        raw = unit.get("humidity_raw")
        level = unit.get("humidity")
        label = f"A{unit_id}"
        if raw not in (None, "", "0", 0):
            readings.append(f"{label} {as_int(raw)}%")
        elif level not in (None, ""):
            readings.append(f"{label} L{as_int(level)}")
    if not readings:
        return "--"
    if len(readings) == 1:
        value = readings[0]
        if value.startswith("A0 "):
            return "AMS " + value[3:]
        return "AMS " + value
    return " ".join(readings[:2])


DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Bambu Direct Monitor</title>
  <style>
    :root { color-scheme: dark; font-family: "Segoe UI", system-ui, sans-serif; }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      min-height: 100svh;
      overflow-x: hidden;
      background: #05070a;
      color: #f8fafc;
      display: flex;
      align-items: stretch;
      justify-content: center;
    }
    main {
      width: 100%;
      max-width: 520px;
      min-height: 100svh;
      padding: 14px;
      display: grid;
      grid-template-rows: auto auto auto auto;
      gap: 12px;
      align-content: start;
    }
    .top {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      min-width: 0;
    }
    h1 { margin: 0; min-width: 0; overflow-wrap: anywhere; font-size: 18px; font-weight: 700; letter-spacing: 0; }
    .state { flex: 0 1 auto; min-width: 0; color: #66f59a; font-size: 14px; font-style: italic; text-align: right; overflow-wrap: anywhere; }
    .ring {
      border: 8px solid #1f2937;
      border-radius: 8px;
      min-height: clamp(190px, 36svh, 270px);
      padding: 18px;
      display: grid;
      gap: 10px;
      align-content: center;
      box-shadow: inset 0 0 0 1px #111a25;
    }
    .progress { color: #32e649; font-size: clamp(42px, 13vw, 54px); font-weight: 800; text-align: center; line-height: 1; }
    .eta { color: #b9dcff; font-size: clamp(28px, 9vw, 38px); font-weight: 800; text-align: center; line-height: 1.1; }
    .finish { color: #dbeafe; font-size: 20px; font-weight: 700; text-align: center; }
    .job { color: #cbd5e1; font-size: 16px; text-align: center; overflow-wrap: anywhere; }
    .grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
    .cell { min-width: 0; min-height: 76px; border: 1px solid #182233; border-radius: 8px; padding: 12px; background: #070b12; }
    .total-cell { grid-column: 1 / -1; }
    .label { color: #8fa2b5; font-size: 12px; margin-bottom: 4px; }
    .value { min-width: 0; overflow-wrap: anywhere; font-size: clamp(18px, 5vw, 20px); font-weight: 700; }
    .total { color: #96f7c2; }
    .foot { color: #64748b; font-size: 12px; text-align: center; }
    @media (max-width: 390px) {
      main { padding: 10px; gap: 10px; }
      .ring { border-width: 6px; padding: 14px; min-height: 190px; }
      .grid { gap: 8px; }
      .cell { min-height: 70px; padding: 10px; }
      .finish { font-size: 18px; }
      .job { font-size: 14px; }
    }
    @media (max-height: 760px) {
      main { padding-top: 8px; padding-bottom: 8px; gap: 8px; }
      h1 { font-size: 16px; }
      .state { font-size: 13px; }
      .ring { min-height: 172px; padding: 12px; gap: 7px; border-width: 6px; }
      .progress { font-size: 42px; }
      .eta { font-size: 30px; }
      .finish { font-size: 17px; }
      .job { font-size: 13px; }
      .grid { gap: 8px; }
      .cell { min-height: 64px; padding: 9px 10px; }
      .label { font-size: 11px; margin-bottom: 3px; }
      .value { font-size: 18px; }
      .foot { font-size: 11px; }
    }
  </style>
</head>
<body>
  <main>
    <section class="top">
      <h1 id="printer">Bambu Printer</h1>
      <div class="state" id="state">--</div>
    </section>
    <section class="ring">
      <div class="progress" id="progress">0%</div>
      <div class="eta" id="eta">ETA --</div>
      <div class="finish" id="finish">Finish --</div>
      <div class="job" id="job">--</div>
    </section>
    <section class="grid">
      <div class="cell"><div class="label">Layer</div><div class="value" id="layer">--</div></div>
      <div class="cell"><div class="label">AMS</div><div class="value" id="ams">--</div></div>
      <div class="cell"><div class="label">Nozzle</div><div class="value" id="nozzle">--</div></div>
      <div class="cell"><div class="label">Bed</div><div class="value" id="bed">--</div></div>
      <div class="cell total-cell"><div class="label">Total Print Hours</div><div class="value total" id="total">--</div></div>
    </section>
    <footer class="foot" id="updated">Waiting for data...</footer>
  </main>
  <script>
    const ids = ["printer","state","progress","eta","finish","job","layer","ams","nozzle","bed","total","updated"];
    const el = Object.fromEntries(ids.map(id => [id, document.getElementById(id)]));
    function setText(id, value) { el[id].textContent = value || "--"; }
    let workingStatusUrl = null;
    async function fetchStatus() {
      const urls = workingStatusUrl ? [workingStatusUrl] : ["/api/status", "status.json"];
      let lastError = null;
      for (const url of urls) {
        try {
          const res = await fetch(url, { cache: "no-store" });
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          workingStatusUrl = url;
          return await res.json();
        } catch (err) {
          lastError = err;
        }
      }
      throw lastError || new Error("No status endpoint");
    }
    async function refresh() {
      try {
        const data = await fetchStatus();
        setText("printer", data.printer);
        setText("state", data.state);
        setText("progress", `${data.progress ?? 0}%`);
        setText("eta", `ETA ${data.remaining || "--"}`);
        setText("finish", `Finish ${data.finish || "--"}`);
        setText("job", data.job);
        setText("layer", data.layer);
        setText("ams", data.ams);
        setText("nozzle", data.nozzle);
        setText("bed", data.bed);
        setText("total", data.total_hours);
        setText("updated", data.updated ? `Updated ${data.updated}` : "Waiting for data...");
      } catch (err) {
        setText("state", "Offline");
        setText("updated", "Dashboard offline");
      }
    }
    refresh();
    setInterval(refresh, 2000);
  </script>
</body>
</html>
"""


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, _format, *_args):
        return

    def send_bytes(self, status, content_type, payload):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("", "/", "/index.html"):
            self.send_bytes(200, "text/html; charset=utf-8", DASHBOARD_HTML.encode("utf-8"))
            return
        if path == "/api/status":
            payload = json.dumps(self.server.app.public_status(), separators=(",", ":")).encode("utf-8")
            self.send_bytes(200, "application/json; charset=utf-8", payload)
            return
        self.send_bytes(404, "text/plain; charset=utf-8", b"Not found")


class FtpPublisher(threading.Thread):
    def __init__(self, cfg, app, events, stop_event):
        super().__init__(daemon=True)
        self.cfg = dict(cfg)
        self.app = app
        self.events = events
        self.stop_event = stop_event
        self.last_error = ""

    def emit(self, kind, payload):
        self.events.put((kind, payload))

    def connect(self):
        ftp = ftplib.FTP()
        ftp.connect(self.cfg.get("ftp_host", ""), 21, timeout=15)
        ftp.login(self.cfg.get("ftp_username", ""), self.cfg.get("ftp_password", ""))
        directory = self.cfg.get("ftp_directory", "").strip()
        if directory:
            ftp.cwd(directory)
        return ftp

    def upload_bytes(self, ftp, filename, payload):
        ftp.storbinary(f"STOR {filename}", io.BytesIO(payload))

    def status_payload(self):
        payload = self.app.public_status()
        payload["generated_at"] = datetime.now().isoformat(timespec="seconds")
        return json.dumps(payload, indent=2).encode("utf-8")

    def publish_once(self, include_html=False):
        with self.connect() as ftp:
            if include_html:
                self.upload_bytes(ftp, "index.html", DASHBOARD_HTML.encode("utf-8"))
            self.upload_bytes(ftp, "status.json", self.status_payload())

    def run(self):
        interval = max(2, as_int(self.cfg.get("ftp_publish_seconds"), 10))
        try:
            self.publish_once(include_html=True)
        except Exception as exc:
            self.last_error = str(exc)
            self.emit("log", f"Dashboard publish failed: {exc}")

        while not self.stop_event.is_set():
            for _ in range(interval):
                if self.stop_event.is_set():
                    return
                time.sleep(1)
            try:
                self.publish_once(include_html=False)
                self.last_error = ""
            except Exception as exc:
                text = str(exc)
                if text != self.last_error:
                    self.last_error = text
                    self.emit("log", f"Dashboard publish failed: {exc}")


def make_client(client_id):
    if hasattr(mqtt, "CallbackAPIVersion"):
        try:
            return mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id=client_id)
        except Exception:
            pass
    return mqtt.Client(client_id=client_id)


class BambuConnection(threading.Thread):
    def __init__(self, cfg, events, stop_event):
        super().__init__(daemon=True)
        self.cfg = cfg.copy()
        self.events = events
        self.stop_event = stop_event
        self.client = None
        self.connected = False
        self.last_pushall = 0
        self.last_status = 0
        self.sequence_id = 1

    def emit(self, kind, payload):
        if not self.stop_event.is_set():
            self.events.put((kind, payload))

    def request_topic(self):
        return f"device/{self.cfg['serial']}/request"

    def report_topic(self):
        return f"device/{self.cfg['serial']}/report"

    def publish_json(self, payload):
        if not self.client or not self.connected:
            return
        self.client.publish(self.request_topic(), json.dumps(payload), qos=0)

    def request_pushall(self):
        payload = {
            "pushing": {
                "sequence_id": str(self.sequence_id),
                "command": "pushall",
                "version": 1,
                "push_target": 1,
            }
        }
        self.sequence_id += 1
        self.publish_json(payload)
        self.last_pushall = time.monotonic()

    def set_chamber_light(self, on):
        for node in ("chamber_light", "chamber_light2"):
            payload = {
                "system": {
                    "sequence_id": str(self.sequence_id),
                    "command": "ledctrl",
                    "led_node": node,
                    "led_mode": "on" if on else "off",
                    "led_on_time": 500,
                    "led_off_time": 500,
                    "loop_times": 0,
                    "interval_time": 0,
                }
            }
            self.sequence_id += 1
            self.publish_json(payload)

    def on_connect(self, client, userdata, flags, rc, *extra):
        self.connected = rc == 0
        if rc == 0:
            self.last_status = time.monotonic()
            self.emit("connection", "Connected")
            client.subscribe(self.report_topic(), qos=0)
            self.emit("log", f"Subscribed to {self.report_topic()}")
            self.request_pushall()
        else:
            self.emit("connection", f"MQTT auth failed: rc={rc}")

    def on_disconnect(self, client, userdata, rc, *extra):
        if self.connected:
            self.emit("connection", f"Disconnected: rc={rc}")
        self.connected = False

    def on_message(self, client, userdata, msg):
        try:
            data = json.loads(msg.payload.decode("utf-8", errors="replace"))
        except Exception:
            return
        print_obj = data.get("print") if isinstance(data, dict) else None
        if (
            isinstance(print_obj, dict)
            and print_obj.keys() - {"command", "sequence_id", "result", "reason", "msg"}
        ):
            self.last_status = time.monotonic()
            self.emit("status", print_obj)

    def run(self):
        mode = self.cfg.get("mode", "cloud")
        broker = self.cfg["printer_ip"].strip() if mode == "lan" else bambu_core.broker_for_region(self.cfg.get("region", "us"))
        serial = self.cfg["serial"].strip().upper()
        username = USERNAME if mode == "lan" else self.cfg.get("cloud_user_id", "").strip()
        password = self.cfg["access_code"].strip() if mode == "lan" else self.cfg.get("cloud_token", "").strip()
        if not broker or not serial or not username or not password:
            self.emit("connection", "Missing printer settings")
            return

        interval = CLOUD_PUSHALL_SECONDS if mode == "cloud" else PUSHALL_SECONDS
        stale_after = CLOUD_PUSHALL_SECONDS if mode == "cloud" else LAN_STALE_STATUS_SECONDS
        retry_seconds = CLOUD_CONNECTION_RETRY_SECONDS if mode == "cloud" else CONNECTION_RETRY_SECONDS
        auto_refresh = self.cfg.get("auto_refresh_enabled", False)
        while not self.stop_event.is_set():
            try:
                client_id = f"bambu_direct_{uuid.uuid4().hex[:10]}"
                self.client = make_client(client_id)
                self.client.username_pw_set(username, password)
                if mode == "lan":
                    self.client.tls_set(cert_reqs=ssl.CERT_NONE)
                    self.client.tls_insecure_set(True)
                else:
                    self.client.tls_set()
                self.client.on_connect = self.on_connect
                self.client.on_disconnect = self.on_disconnect
                self.client.on_message = self.on_message

                self.emit("connection", f"Connecting to {broker}:{PORT}")
                self.client.connect(broker, PORT, keepalive=30 if mode == "cloud" else 60)

                while not self.stop_event.is_set():
                    rc = self.client.loop(timeout=1.0)
                    if self.stop_event.is_set() or rc not in (mqtt.MQTT_ERR_SUCCESS, mqtt.MQTT_ERR_AGAIN):
                        break
                    if not self.connected:
                        continue

                    now = time.monotonic()
                    since_request = now - self.last_pushall
                    if since_request >= interval:
                        self.request_pushall()
                    elif (
                        auto_refresh
                        and now - self.last_status >= stale_after
                        and since_request >= STATUS_REPLY_TIMEOUT_SECONDS
                    ):
                        self.emit("connection", "Refreshing connection")
                        break
            except Exception as exc:
                self.emit("connection", f"Connection error: {exc}")
            finally:
                self.connected = False
                try:
                    if self.client:
                        self.client.disconnect()
                except Exception:
                    pass
            self.stop_event.wait(retry_seconds)


def choose_device(parent, devices):
    if len(devices) == 1:
        return devices[0]

    dialog = tk.Toplevel(parent)
    dialog.title("Pick Bambu Printer")
    dialog.resizable(False, False)
    dialog.transient(parent)
    dialog.grab_set()
    result = {"device": None}

    body = ttk.Frame(dialog, padding=16)
    body.grid(row=0, column=0, sticky="nsew")
    ttk.Label(body, text="Select the printer to monitor:").grid(row=0, column=0, sticky="w")
    listbox = tk.Listbox(body, width=72, height=min(10, len(devices)), activestyle="dotbox")
    listbox.grid(row=1, column=0, sticky="ew", pady=(8, 10))

    for dev in devices:
        listbox.insert("end", bambu_core.device_label(dev))
    listbox.selection_set(0)

    buttons = ttk.Frame(body)
    buttons.grid(row=2, column=0, sticky="e")

    def pick():
        selection = listbox.curselection()
        if selection:
            result["device"] = devices[selection[0]]
            dialog.destroy()

    def cancel():
        dialog.destroy()

    ttk.Button(buttons, text="Cancel", command=cancel).pack(side="right", padx=(8, 0))
    ttk.Button(buttons, text="Use Selected", command=pick).pack(side="right")
    listbox.bind("<Double-Button-1>", lambda _event: pick())
    dialog.bind("<Return>", lambda _event: pick())
    dialog.bind("<Escape>", lambda _event: cancel())
    dialog.protocol("WM_DELETE_WINDOW", cancel)
    parent.wait_window(dialog)
    return result["device"]


class SettingsDialog(tk.Toplevel):
    def __init__(self, master, cfg):
        super().__init__(master)
        self.title("Bambu Printer Settings")
        self.result = None
        self.transient(master)
        self.fields = {}

        self.vars = {
            "mode": tk.StringVar(value=cfg.get("mode", "cloud")),
            "region": tk.StringVar(value=cfg.get("region", "us")),
            "printer_name": tk.StringVar(value=cfg.get("printer_name", "")),
            "printer_ip": tk.StringVar(value=cfg.get("printer_ip", "")),
            "serial": tk.StringVar(value=cfg.get("serial", "")),
            "access_code": tk.StringVar(value=cfg.get("access_code", "")),
            "cloud_user_id": tk.StringVar(value=cfg.get("cloud_user_id", "")),
            "cloud_token": tk.StringVar(value=cfg.get("cloud_token", "")),
            "auto_refresh_enabled": tk.BooleanVar(value=bool(cfg.get("auto_refresh_enabled", False))),
            "total_print_hours": tk.StringVar(
                value=f"{as_float(cfg.get('total_print_seconds'), 0.0) / 3600.0:.2f}"
            ),
            "web_enabled": tk.BooleanVar(value=bool(cfg.get("web_enabled", False))),
            "web_port": tk.StringVar(value=str(as_int(cfg.get("web_port"), 8765) or 8765)),
            "ftp_publish_enabled": tk.BooleanVar(value=bool(cfg.get("ftp_publish_enabled", False))),
            "ftp_host": tk.StringVar(value=cfg.get("ftp_host", "")),
            "ftp_username": tk.StringVar(value=cfg.get("ftp_username", "")),
            "ftp_password": tk.StringVar(value=cfg.get("ftp_password", "")),
            "ftp_directory": tk.StringVar(value=cfg.get("ftp_directory", "")),
            "ftp_public_url": tk.StringVar(value=cfg.get("ftp_public_url", "")),
            "ftp_publish_seconds": tk.StringVar(value=str(as_int(cfg.get("ftp_publish_seconds"), 10) or 10)),
            "always_on_top": tk.BooleanVar(value=bool(cfg.get("always_on_top", True))),
        }

        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.tabs = ttk.Notebook(self)
        self.tabs.grid(row=0, column=0, sticky="nsew", padx=12, pady=(12, 0))
        self.tabs.enable_traversal()
        self.connection_tab, connection = self.add_tab("Connection")
        self.appearance_tab, appearance = self.add_tab("Appearance")
        self.dashboard_tab, dashboard = self.add_tab("Dashboard")

        ttk.Label(connection, text="Connection mode").grid(row=0, column=0, sticky="w", pady=4)
        mode = ttk.Combobox(connection, textvariable=self.vars["mode"], values=("cloud", "lan"), width=1, state="readonly")
        mode.grid(row=0, column=1, sticky="ew", pady=4, padx=(12, 0))

        ttk.Label(connection, text="Region").grid(row=1, column=0, sticky="w", pady=4)
        region = ttk.Combobox(connection, textvariable=self.vars["region"], values=("us", "cn"), width=1, state="readonly")
        region.grid(row=1, column=1, sticky="ew", pady=4, padx=(12, 0))

        ttk.Checkbutton(
            connection, text="Auto-refresh connection", variable=self.vars["auto_refresh_enabled"],
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 2))
        self.add_note(
            connection, 3,
            "Reconnects after 60 seconds without updates in LAN mode or 5 minutes in Cloud mode "
            "if the printer hasn't answered its latest status request."
        )

        ttk.Button(connection, text="Cloud sign in / pick printer", command=self.cloud_setup).grid(
            row=4, column=0, columnspan=2, sticky="ew", pady=(4, 8)
        )
        self.add_entries(connection, 5, (
            ("Printer name", "printer_name", False),
            ("Printer IP (LAN only)", "printer_ip", False),
            ("Serial number", "serial", False),
            ("LAN access code", "access_code", True),
            ("Cloud user ID", "cloud_user_id", False),
            ("Cloud token", "cloud_token", True),
        ))
        self.add_note(
            connection, 11,
            "Cloud mode stores an access token from Bambu. For LAN mode, enable LAN mode on the printer."
        )

        ttk.Checkbutton(
            appearance, text="Keep monitor always on top", variable=self.vars["always_on_top"],
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=4)
        self.add_entries(appearance, 1, (("Total print hours", "total_print_hours", False),))

        ttk.Checkbutton(
            dashboard,
            text="Enable read-only phone dashboard",
            variable=self.vars["web_enabled"],
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=4)
        self.add_entries(dashboard, 1, (("Dashboard port", "web_port", False),))

        ttk.Checkbutton(
            dashboard,
            text="Publish dashboard to website by FTP",
            variable=self.vars["ftp_publish_enabled"],
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(12, 4))
        self.add_entries(dashboard, 3, (
            ("FTP host", "ftp_host", False),
            ("FTP username", "ftp_username", False),
            ("FTP password", "ftp_password", True),
            ("FTP directory", "ftp_directory", False),
            ("Public URL", "ftp_public_url", False),
            ("Publish seconds", "ftp_publish_seconds", False),
        ))
        for tab_body in (connection, appearance, dashboard):
            self.bind_tab_scrolling(tab_body)

        buttons = ttk.Frame(self)
        buttons.grid(row=1, column=0, sticky="e", padx=12, pady=12)
        ttk.Button(buttons, text="Cancel", command=self.cancel).pack(side="right", padx=(8, 0))
        ttk.Button(buttons, text="OK", command=self.save).pack(side="right")

        self.bind("<Return>", lambda _event: self.save())
        self.bind("<Escape>", lambda _event: self.cancel())
        self.protocol("WM_DELETE_WINDOW", self.cancel)
        self.fit_to_screen(master)
        self.grab_set()
        self.after_idle(mode.focus_set)

    def fit_to_screen(self, master):
        left, top, right, bottom = 0, 0, self.winfo_screenwidth(), self.winfo_screenheight()
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class MonitorInfo(ctypes.Structure):
                _fields_ = [
                    ("size", wintypes.DWORD),
                    ("monitor", wintypes.RECT),
                    ("work_area", wintypes.RECT),
                    ("flags", wintypes.DWORD),
                ]

            monitor_for_window = ctypes.windll.user32.MonitorFromWindow
            monitor_for_window.argtypes = (wintypes.HWND, wintypes.DWORD)
            monitor_for_window.restype = wintypes.HMONITOR
            get_monitor_info = ctypes.windll.user32.GetMonitorInfoW
            get_monitor_info.argtypes = (wintypes.HMONITOR, ctypes.POINTER(MonitorInfo))
            monitor = monitor_for_window(master.winfo_id(), 2)  # Nearest monitor if the window is off-screen.
            info = MonitorInfo(size=ctypes.sizeof(MonitorInfo))
            if monitor and get_monitor_info(monitor, ctypes.byref(info)):
                work = info.work_area
                left, top, right, bottom = work.left, work.top, work.right, work.bottom

        area_width, area_height = right - left, bottom - top
        width = min(500, area_width - 24)
        height = min(440, area_height - 64)
        x = left + (area_width - width) // 2
        y = top + (area_height - height - 32) // 2
        self.minsize(min(340, width), min(200, height))
        self.geometry(f"{width}x{height}+{x}+{y}")

    def add_tab(self, name):
        tab = ttk.Frame(self.tabs)
        self.tabs.add(tab, text=name)
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(0, weight=1)

        background = ttk.Style(self).lookup("TFrame", "background") or self.cget("background")
        canvas = tk.Canvas(tab, width=1, height=1, highlightthickness=0, background=background)
        canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(tab, orient="vertical", command=canvas.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")

        def update_scrollbar(first, last):
            scrollbar.set(first, last)
            if float(first) == 0.0 and float(last) == 1.0:
                scrollbar.grid_remove()
            else:
                scrollbar.grid()

        canvas.configure(yscrollcommand=update_scrollbar)
        body = ttk.Frame(canvas, padding=12)
        body.columnconfigure(1, weight=1)
        window = canvas.create_window(0, 0, window=body, anchor="nw")
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(window, width=event.width))
        body.bind("<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox(window)))
        return tab, body

    def add_entries(self, parent, start_row, fields):
        for row, (label, key, secret) in enumerate(fields, start=start_row):
            ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=4)
            field = ttk.Entry(parent, textvariable=self.vars[key], width=1, show="*" if secret else "")
            field.grid(row=row, column=1, sticky="ew", pady=4, padx=(12, 0))
            self.fields[key] = field

    def add_note(self, parent, row, text):
        note = ttk.Label(parent, text=text, wraplength=380)
        note.grid(row=row, column=0, columnspan=2, sticky="ew", pady=(2, 8))
        parent.bind("<Configure>", lambda event: note.configure(wraplength=max(1, event.width - 24)), add=True)

    def bind_tab_scrolling(self, body):
        canvas = body.master

        def scroll(event):
            steps = max(1, abs(event.delta) // 120)
            canvas.yview_scroll(-steps if event.delta > 0 else steps, "units")
            return "break"

        def reveal_field(event):
            field = event.widget
            top = canvas.canvasy(0)
            height = canvas.winfo_height()
            field_top = field.winfo_y()
            field_bottom = field_top + field.winfo_height()
            if field_top < top:
                canvas.yview_moveto(field_top / body.winfo_height())
            elif field_bottom > top + height:
                canvas.yview_moveto((field_bottom - height) / body.winfo_height())

        for widget in (canvas, body, *body.winfo_children()):
            widget.bind("<MouseWheel>", scroll)
        for field in body.winfo_children():
            field.bind("<FocusIn>", reveal_field)

    def cloud_setup(self):
        region = self.vars["region"].get() or "us"
        email = simpledialog.askstring("Bambu Cloud", "Bambu Lab email:", parent=self)
        if not email:
            return
        password = simpledialog.askstring("Bambu Cloud", "Bambu Lab password:", show="*", parent=self)
        if not password:
            return
        try:
            data = bambu_core.cloud_login(email, password, region)
            token = bambu_core.cloud_extract_token(data)
            if not token:
                login_type = data.get("loginType", "")
                tfa_key = data.get("tfaKey") or ""
                if login_type == "tfa" or (not login_type and tfa_key):
                    code = simpledialog.askstring("Bambu Cloud", "Authenticator code:", parent=self)
                    if not code:
                        return
                    token = bambu_core.cloud_verify_totp(code.strip(), tfa_key)
                elif login_type == "verifyCode":
                    code = simpledialog.askstring("Bambu Cloud", "Email verification code:", parent=self)
                    if not code:
                        return
                    data = bambu_core.cloud_verify_email(email, code.strip(), region)
                    token = bambu_core.cloud_extract_token(data)
                else:
                    raise RuntimeError(f"Unknown login response: {json.dumps(data)[:300]}")
            if not token:
                raise RuntimeError("No access token came back from Bambu.")

            user_id = bambu_core.resolve_user_id(token, region)
            devices = bambu_core.cloud_fetch_devices(token, region)
            if not devices:
                raise RuntimeError("No printers were found on this Bambu account.")
            dev = choose_device(self, devices)
            if not dev:
                return
            self.vars["mode"].set("cloud")
            self.vars["printer_name"].set(dev.get("name") or "Bambu Printer")
            self.vars["serial"].set((dev.get("dev_id") or "").upper())
            self.vars["cloud_user_id"].set(user_id)
            self.vars["cloud_token"].set(token)
            messagebox.showinfo("Bambu Cloud", "Cloud setup complete. Click OK to connect.", parent=self)
        except Exception as exc:
            messagebox.showerror("Bambu Cloud", str(exc), parent=self)

    def show_settings_error(self, tab, field, message, title="Invalid settings"):
        self.tabs.select(tab)
        messagebox.showerror(title, message, parent=self)
        self.fields[field].focus_set()

    def save(self):
        mode = self.vars["mode"].get()
        try:
            total_print_hours = max(0.0, float(self.vars["total_print_hours"].get().strip() or "0"))
        except ValueError:
            self.show_settings_error(self.appearance_tab, "total_print_hours", "Total print hours must be a number.")
            return
        web_port = as_int(self.vars["web_port"].get(), 8765)
        if web_port < 1 or web_port > 65535:
            self.show_settings_error(self.dashboard_tab, "web_port", "Dashboard port must be between 1 and 65535.")
            return
        ftp_interval = as_int(self.vars["ftp_publish_seconds"].get(), 10)
        if ftp_interval < 2:
            self.show_settings_error(
                self.dashboard_tab, "ftp_publish_seconds", "FTP publish seconds must be 2 or greater."
            )
            return
        ftp_enabled = bool(self.vars["ftp_publish_enabled"].get())
        if ftp_enabled and not self.vars["ftp_host"].get().strip():
            self.show_settings_error(
                self.dashboard_tab, "ftp_host", "FTP host is required when FTP publishing is enabled."
            )
            return
        cfg = {
            "mode": mode,
            "region": self.vars["region"].get() or "us",
            "printer_name": self.vars["printer_name"].get().strip() or "Bambu Printer",
            "printer_ip": self.vars["printer_ip"].get().strip(),
            "serial": self.vars["serial"].get().strip().upper(),
            "access_code": self.vars["access_code"].get().strip(),
            "cloud_user_id": self.vars["cloud_user_id"].get().strip(),
            "cloud_token": self.vars["cloud_token"].get().strip(),
            "auto_refresh_enabled": bool(self.vars["auto_refresh_enabled"].get()),
            "total_print_seconds": total_print_hours * 3600.0,
            "web_enabled": bool(self.vars["web_enabled"].get()),
            "web_port": web_port,
            "ftp_publish_enabled": ftp_enabled,
            "ftp_host": self.vars["ftp_host"].get().strip(),
            "ftp_username": self.vars["ftp_username"].get().strip(),
            "ftp_password": self.vars["ftp_password"].get(),
            "ftp_directory": self.vars["ftp_directory"].get().strip(),
            "ftp_public_url": self.vars["ftp_public_url"].get().strip(),
            "ftp_publish_seconds": ftp_interval,
            "always_on_top": bool(self.vars["always_on_top"].get()),
        }
        required = {
            "lan": ("printer_ip", "serial", "access_code"),
            "cloud": ("serial", "cloud_user_id", "cloud_token"),
        }
        for field in required.get(mode, ()):
            if not cfg[field]:
                message = (
                    "LAN mode requires printer IP, serial, and LAN access code."
                    if mode == "lan" else "Cloud mode requires Cloud sign in / pick printer."
                )
                self.show_settings_error(self.connection_tab, field, message, title="Missing settings")
                return
        self.result = cfg
        self.destroy()

    def cancel(self):
        self.destroy()


class LayoutDialog(tk.Toplevel):
    def __init__(self, master, cfg):
        super().__init__(master)
        self.title("Gauge Layout Editor")
        self.resizable(False, False)
        self.result = None
        self.transient(master)
        self.grab_set()

        self.vars = {}
        layout = normalize_layout_fields(cfg.get("layout_fields"))

        body = ttk.Frame(self, padding=16)
        body.grid(row=0, column=0, sticky="nsew")

        ttk.Label(body, text="Field").grid(row=0, column=0, sticky="w", padx=(0, 10), pady=(0, 6))
        ttk.Label(body, text="X %").grid(row=0, column=1, sticky="w", padx=4, pady=(0, 6))
        ttk.Label(body, text="Y %").grid(row=0, column=2, sticky="w", padx=4, pady=(0, 6))
        ttk.Label(body, text="Size").grid(row=0, column=3, sticky="w", padx=4, pady=(0, 6))

        for row, key in enumerate(LOWER_FIELD_ORDER, start=1):
            defaults = LOWER_FIELD_LAYOUT[key]
            values = layout[key]
            self.vars[key] = {
                "x": tk.DoubleVar(value=values["x"]),
                "y": tk.DoubleVar(value=values["y"]),
                "size": tk.IntVar(value=values["size"]),
            }
            ttk.Label(body, text=defaults["label"]).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=4)
            ttk.Spinbox(body, from_=5, to=95, increment=1, width=6, textvariable=self.vars[key]["x"]).grid(
                row=row, column=1, sticky="w", padx=4, pady=4
            )
            ttk.Spinbox(body, from_=35, to=95, increment=1, width=6, textvariable=self.vars[key]["y"]).grid(
                row=row, column=2, sticky="w", padx=4, pady=4
            )
            ttk.Spinbox(body, from_=6, to=32, increment=1, width=6, textvariable=self.vars[key]["size"]).grid(
                row=row, column=3, sticky="w", padx=4, pady=4
            )

        hint = ttk.Label(
            body,
            text="X and Y are percentages of the monitor window. Use Y values from about 35 to 95 for the lower display area.",
            wraplength=420,
            foreground="#555555",
        )
        hint.grid(row=len(LOWER_FIELD_ORDER) + 1, column=0, columnspan=4, sticky="w", pady=(10, 8))

        buttons = ttk.Frame(body)
        buttons.grid(row=len(LOWER_FIELD_ORDER) + 2, column=0, columnspan=4, sticky="e")
        ttk.Button(buttons, text="Reset Defaults", command=self.reset_defaults).pack(side="left", padx=(0, 12))
        ttk.Button(buttons, text="Cancel", command=self.cancel).pack(side="right", padx=(8, 0))
        ttk.Button(buttons, text="Save", command=self.save).pack(side="right")

        self.bind("<Return>", lambda _event: self.save())
        self.bind("<Escape>", lambda _event: self.cancel())
        self.protocol("WM_DELETE_WINDOW", self.cancel)

    def reset_defaults(self):
        for key, defaults in LOWER_FIELD_LAYOUT.items():
            self.vars[key]["x"].set(defaults["x"])
            self.vars[key]["y"].set(defaults["y"])
            self.vars[key]["size"].set(defaults["size"])

    def save(self):
        layout = {}
        for key in LOWER_FIELD_ORDER:
            layout[key] = {
                "x": self.vars[key]["x"].get(),
                "y": self.vars[key]["y"].get(),
                "size": self.vars[key]["size"].get(),
            }
        self.result = normalize_layout_fields(layout)
        self.destroy()

    def cancel(self):
        self.destroy()


class MonitorApp:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("Bambu Direct Monitor")
        self.cfg = load_config()
        self.events = queue.Queue()
        self.stop_event = threading.Event()
        self.worker = None
        self.data_lock = threading.RLock()
        self.web_server = None
        self.web_thread = None
        self.ftp_stop_event = threading.Event()
        self.ftp_publisher = None
        self.status = {}
        self.last_update = None
        self.connection_text = "Not connected"
        self.display = {
            "printer": self.cfg.get("printer_name", "Bambu Printer"),
            "state": "--",
            "job": "--",
            "progress": 0,
            "remaining": "--",
            "finish": "--",
            "nozzle": "--",
            "bed": "--",
            "chamber": "--",
            "layer": "--",
            "wifi": "--",
            "ams": "--",
            "total_hours": format_total_hours(self.cfg.get("total_print_seconds", 0)),
            "errors": "",
        }
        self.drag_origin = None
        self.print_timer_active = False
        self.print_timer_last_ts = None
        self.print_timer_last_save = time.time()

        self.build_ui()
        self.root.geometry(f"{self.cfg.get('window_width', 260)}x{self.cfg.get('window_height', 260)}")
        self.root.minsize(210, 210)
        self.root.resizable(True, True)
        if self.cfg.get("frameless", True):
            self.root.overrideredirect(True)
        self.root.attributes("-topmost", bool(self.cfg.get("always_on_top", True)))
        self.root.protocol("WM_DELETE_WINDOW", self.close)

        if not config_ready(self.cfg):
            self.root.after(200, self.open_settings)
        else:
            self.start_connection()
        self.start_web_server()
        self.start_ftp_publisher()
        self.root.after(200, self.process_events)
        self.root.after(1000, self.tick)

    def build_ui(self):
        self.root.configure(bg="#05070a")
        self.canvas = tk.Canvas(self.root, bg="#05070a", highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda _event: self.draw_face())
        self.canvas.bind("<ButtonPress-1>", self.start_drag)
        self.canvas.bind("<B1-Motion>", self.drag_window)
        self.canvas.bind("<Double-Button-1>", lambda _event: self.open_settings())
        self.canvas.bind("<Button-3>", self.show_menu)

        self.menu = tk.Menu(self.root, tearoff=0)
        self.menu.add_command(label="Settings", command=self.open_settings)
        self.menu.add_command(label="Layout Editor", command=self.open_layout_editor)
        self.menu.add_command(label="Dashboard Info", command=self.show_dashboard_info)
        self.menu.add_command(label="Reconnect", command=self.reconnect)
        self.menu.add_separator()
        self.menu.add_command(label="Light On", command=lambda: self.send_light(True))
        self.menu.add_command(label="Light Off", command=lambda: self.send_light(False))
        self.menu.add_separator()
        self.menu.add_command(label="Toggle Always On Top", command=self.toggle_topmost)
        self.menu.add_command(label="Exit", command=self.close)
        self.draw_face()

    def start_drag(self, event):
        self.drag_origin = (event.x_root, event.y_root, self.root.winfo_x(), self.root.winfo_y())

    def drag_window(self, event):
        if not self.drag_origin:
            return
        start_x, start_y, win_x, win_y = self.drag_origin
        self.root.geometry(f"+{win_x + event.x_root - start_x}+{win_y + event.y_root - start_y}")

    def show_menu(self, event):
        self.menu.tk_popup(event.x_root, event.y_root)

    def toggle_topmost(self):
        value = not bool(self.cfg.get("always_on_top", True))
        self.cfg["always_on_top"] = value
        save_config(self.cfg)
        self.root.attributes("-topmost", value)

    def fit_text(self, text, max_chars):
        text = as_text(text)
        if len(text) <= max_chars:
            return text
        return text[:max(1, max_chars - 1)] + "..."

    def draw_edge_progress(self, x0, y0, x1, y1, progress, accent):
        c = self.canvas
        width = max(5, int(min(x1 - x0, y1 - y0) * 0.035))
        c.create_rectangle(x0, y0, x1, y1, outline="#1f2937", width=width)

        perimeter = 2 * ((x1 - x0) + (y1 - y0))
        remaining = perimeter * max(0, min(100, progress)) / 100.0
        segments = (
            (x0, y0, x1, y0),
            (x1, y0, x1, y1),
            (x1, y1, x0, y1),
            (x0, y1, x0, y0),
        )
        for sx0, sy0, sx1, sy1 in segments:
            length = ((sx1 - sx0) ** 2 + (sy1 - sy0) ** 2) ** 0.5
            if remaining <= 0:
                break
            draw_length = min(remaining, length)
            ratio = draw_length / length if length else 0
            ex = sx0 + (sx1 - sx0) * ratio
            ey = sy0 + (sy1 - sy0) * ratio
            c.create_line(sx0, sy0, ex, ey, fill=accent, width=width, capstyle=tk.PROJECTING)
            remaining -= draw_length

    def draw_layout_text(self, key, text, color, weight="bold", max_chars=None):
        layout = normalize_layout_fields(self.cfg.get("layout_fields")).get(key, LOWER_FIELD_LAYOUT[key])
        w = max(210, self.canvas.winfo_width())
        h = max(210, self.canvas.winfo_height())
        value = self.fit_text(text, max_chars) if max_chars else text
        self.canvas.create_text(
            w * (layout["x"] / 100.0),
            h * (layout["y"] / 100.0),
            text=value,
            fill=color,
            font=("Segoe UI", int(layout["size"]), weight),
        )

    def draw_face(self):
        c = self.canvas
        c.delete("all")
        w = max(210, c.winfo_width())
        h = max(210, c.winfo_height())
        size = min(w, h)
        cx, cy = w / 2, h / 2
        panel_pad = max(12, int(size * 0.055))
        panel = (panel_pad, panel_pad, w - panel_pad, h - panel_pad)
        content_top = panel_pad + 8
        content_h = max(160, h - (panel_pad * 2) - 30)
        y_at = lambda fraction: content_top + content_h * fraction
        progress = max(0, min(100, int(self.display.get("progress", 0))))
        connected = self.connection_text.lower().startswith(("connected", "requested", "subscribed"))
        alert = bool(self.display.get("errors"))
        accent = "#ff4d4d" if alert else "#32e649"
        muted = "#8fa2b5"

        font_scale = size / 300.0
        c.create_rectangle(0, 0, w, h, fill="#05070a", outline="")
        c.create_rectangle(panel, fill="#06080d", outline="#111a25", width=1)
        self.draw_edge_progress(panel_pad / 2, panel_pad / 2, w - panel_pad / 2, h - panel_pad / 2, progress, accent)

        dot_color = "#32e649" if connected else "#64748b"
        dot_y = y_at(0.04)
        c.create_oval(panel_pad + 4, dot_y - 3, panel_pad + 10, dot_y + 3, fill=dot_color, outline="")
        pct_font = max(12, int(22 * font_scale))
        state_font = max(9, int(13 * font_scale))
        c.create_text(cx, y_at(0.04), text=f"{progress}%", fill=accent, font=("Segoe UI", pct_font, "bold"))
        c.create_text(cx, y_at(0.13), text=self.fit_text(self.display.get("state"), 14).lower(),
                      fill="#66f59a", font=("Segoe UI", state_font, "italic"))

        printer_w = size * 0.12
        printer_h = size * 0.12
        px0 = cx - printer_w / 2
        py0 = y_at(0.20)
        c.create_rectangle(px0, py0, px0 + printer_w, py0 + printer_h, outline=accent, width=2)
        c.create_rectangle(px0 + printer_w * 0.22, py0 + printer_h * 0.18,
                           px0 + printer_w * 0.78, py0 + printer_h * 0.54, fill=accent, outline="")
        c.create_line(px0 + printer_w * 0.5, py0 + printer_h * 0.54,
                      px0 + printer_w * 0.5, py0 + printer_h * 0.86, fill=accent, width=2)

        metric_font = max(9, int(12 * font_scale))
        label_font = max(7, int(8 * font_scale))
        metric_y = y_at(0.27)
        left_x = panel_pad + size * 0.19
        right_x = w - panel_pad - size * 0.19
        c.create_text(left_x, metric_y, text=self.display.get("nozzle", "--"),
                      fill="#f8fafc", font=("Segoe UI", metric_font, "bold"), anchor="center")
        c.create_text(right_x, metric_y, text=self.display.get("bed", "--"),
                      fill="#f8fafc", font=("Segoe UI", metric_font, "bold"), anchor="center")
        c.create_text(left_x, y_at(0.33), text="nozzle", fill=muted, font=("Segoe UI", label_font))
        c.create_text(right_x, y_at(0.33), text="bed", fill=muted, font=("Segoe UI", label_font))

        self.draw_layout_text("eta", f"ETA  {self.display.get('remaining', '--')}", "#b9dcff")
        self.draw_layout_text("finish", f"Finish {self.display.get('finish', '--')}", "#dbeafe")
        self.draw_layout_text("layer", f"Layer: {self.display.get('layer', '--')}", "#f8fafc")
        self.draw_layout_text("job", self.display.get("job", "--"), "#cbd5e1", weight="normal", max_chars=28)
        self.draw_layout_text("ams", self.display.get("ams", "--"), "#d5f9ff")
        self.draw_layout_text("total", f"Total Print Hours {self.display.get('total_hours', '--')}", "#96f7c2")

        footer = self.fit_text(self.connection_text, 36)
        c.create_text(cx, h - panel_pad - 5, text=footer, fill="#64748b", font=("Segoe UI", max(7, int(8 * font_scale))))
        c.create_text(w - panel_pad - 15, panel_pad + 13, text="...", fill="#64748b", font=("Segoe UI", max(10, int(15 * font_scale)), "bold"))

    def start_connection(self):
        self.update_print_timer(active=False)
        self.stop_worker()
        self.stop_event = threading.Event()
        self.worker = BambuConnection(self.cfg, self.events, self.stop_event)
        self.worker.start()

    def stop_worker(self):
        if self.worker:
            self.stop_event.set()
            self.worker = None

    def reconnect(self):
        self.connection_text = "Reconnecting"
        self.update_print_timer(active=False)
        self.draw_face()
        self.start_connection()

    def send_light(self, on):
        if self.worker and self.worker.connected:
            self.worker.set_chamber_light(on)
            self.connection_text = "Sent chamber light command"
            self.draw_face()
        else:
            messagebox.showwarning("Not connected", "The printer is not connected yet.", parent=self.root)

    def public_status(self):
        with self.data_lock:
            return {
                "printer": self.display.get("printer", "Bambu Printer"),
                "state": self.display.get("state", "--"),
                "job": self.display.get("job", "--"),
                "progress": max(0, min(100, as_int(self.display.get("progress"), 0))),
                "remaining": self.display.get("remaining", "--"),
                "finish": self.display.get("finish", "--"),
                "nozzle": self.display.get("nozzle", "--"),
                "bed": self.display.get("bed", "--"),
                "chamber": self.display.get("chamber", "--"),
                "layer": self.display.get("layer", "--"),
                "wifi": self.display.get("wifi", "--"),
                "ams": self.display.get("ams", "--"),
                "total_hours": self.display.get("total_hours", "--"),
                "updated": self.last_update,
            }

    def dashboard_url(self):
        port = as_int(self.cfg.get("web_port"), 8765) or 8765
        return f"http://<this-pc-ip>:{port}"

    def start_web_server(self):
        self.stop_web_server()
        if not bool(self.cfg.get("web_enabled", False)):
            return
        port = as_int(self.cfg.get("web_port"), 8765) or 8765
        try:
            server = ThreadingHTTPServer(("0.0.0.0", port), DashboardHandler)
            server.app = self
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.web_server = server
            self.web_thread = thread
        except Exception as exc:
            self.web_server = None
            self.web_thread = None
            self.connection_text = f"Dashboard failed: {exc}"

    def stop_web_server(self):
        if not self.web_server:
            return
        try:
            self.web_server.shutdown()
            self.web_server.server_close()
        except Exception:
            pass
        self.web_server = None
        self.web_thread = None

    def start_ftp_publisher(self):
        self.stop_ftp_publisher()
        if not bool(self.cfg.get("ftp_publish_enabled", False)):
            return
        if not self.cfg.get("ftp_host") or not self.cfg.get("ftp_username"):
            return
        self.ftp_stop_event = threading.Event()
        self.ftp_publisher = FtpPublisher(self.cfg, self, self.events, self.ftp_stop_event)
        self.ftp_publisher.start()

    def stop_ftp_publisher(self):
        if not self.ftp_publisher:
            return
        self.ftp_stop_event.set()
        self.ftp_publisher = None

    def show_dashboard_info(self):
        lines = []
        if bool(self.cfg.get("web_enabled", False)):
            lines.extend([
                "Local dashboard:",
                self.dashboard_url(),
                "",
                "Local JSON:",
                f"{self.dashboard_url()}/api/status",
            ])
        if bool(self.cfg.get("ftp_publish_enabled", False)):
            if lines:
                lines.append("")
            lines.extend([
                "Published dashboard:",
                self.cfg.get("ftp_public_url") or "(public URL not set)",
                "",
                "Published JSON:",
                ((self.cfg.get("ftp_public_url") or "").rstrip("/") + "/status.json") if self.cfg.get("ftp_public_url") else "(public URL not set)",
            ])
        if not lines:
            lines = ["Dashboards are disabled. Enable one in Settings."]
        messagebox.showinfo(
            "Dashboard",
            "\n".join(lines),
            parent=self.root,
        )

    def open_settings(self):
        old_web_enabled = bool(self.cfg.get("web_enabled", False))
        old_web_port = as_int(self.cfg.get("web_port"), 8765)
        old_ftp = (
            bool(self.cfg.get("ftp_publish_enabled", False)),
            self.cfg.get("ftp_host", ""),
            self.cfg.get("ftp_username", ""),
            self.cfg.get("ftp_password", ""),
            self.cfg.get("ftp_directory", ""),
            self.cfg.get("ftp_public_url", ""),
            as_int(self.cfg.get("ftp_publish_seconds"), 10),
        )
        dialog = SettingsDialog(self.root, self.cfg)
        self.root.wait_window(dialog)
        if dialog.result:
            self.cfg.update(dialog.result)
            self.display["total_hours"] = format_total_hours(self.cfg.get("total_print_seconds", 0))
            save_config(self.cfg)
            self.root.attributes("-topmost", bool(self.cfg.get("always_on_top", True)))
            self.display["printer"] = self.cfg.get("printer_name", "Bambu Printer")
            if old_web_enabled != bool(self.cfg.get("web_enabled", False)) or old_web_port != as_int(self.cfg.get("web_port"), 8765):
                self.start_web_server()
            new_ftp = (
                bool(self.cfg.get("ftp_publish_enabled", False)),
                self.cfg.get("ftp_host", ""),
                self.cfg.get("ftp_username", ""),
                self.cfg.get("ftp_password", ""),
                self.cfg.get("ftp_directory", ""),
                self.cfg.get("ftp_public_url", ""),
                as_int(self.cfg.get("ftp_publish_seconds"), 10),
            )
            if old_ftp != new_ftp:
                self.start_ftp_publisher()
            self.draw_face()
            self.start_connection()

    def open_layout_editor(self):
        dialog = LayoutDialog(self.root, self.cfg)
        self.root.wait_window(dialog)
        if dialog.result:
            self.cfg["layout_fields"] = dialog.result
            save_config(self.cfg)
            self.draw_face()

    def process_events(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "connection":
                    self.connection_text = payload
                    if not payload.lower().startswith("connected"):
                        self.update_print_timer(active=False)
                    self.draw_face()
                elif kind == "status":
                    self.apply_status(payload)
                elif kind == "log":
                    self.connection_text = payload
                    self.draw_face()
        except queue.Empty:
            pass
        self.root.after(200, self.process_events)

    def tick(self):
        self.update_print_timer(time.time(), persist=True)
        self.draw_face()
        self.root.after(1000, self.tick)

    def update_print_timer(self, now=None, active=None, persist=True):
        now = now or time.time()
        if active is None:
            active = self.print_timer_active

        last_ts = self.print_timer_last_ts
        if last_ts is not None and self.print_timer_active:
            interval = CLOUD_PUSHALL_SECONDS if self.cfg.get("mode", "cloud") == "cloud" else PUSHALL_SECONDS
            max_elapsed = max(5, (interval * 2) + 10)
            elapsed = max(0.0, min(now - last_ts, max_elapsed))
            self.add_print_seconds(elapsed)

        self.print_timer_active = bool(active)
        self.print_timer_last_ts = now
        self.display["total_hours"] = format_total_hours(self.cfg.get("total_print_seconds", 0))

        if persist and now - self.print_timer_last_save >= PRINT_TIMER_SAVE_SECONDS:
            self.print_timer_last_save = now
            try:
                save_config(self.cfg)
            except OSError as exc:
                self.events.put(("log", f"Config save failed: {exc}"))

    def add_print_seconds(self, seconds):
        seconds = max(0.0, as_float(seconds, 0.0))
        if seconds <= 0:
            return
        self.cfg["total_print_seconds"] = as_float(self.cfg.get("total_print_seconds"), 0.0) + seconds
        self.cfg["print_timer_job_accounted_seconds"] = (
            as_float(self.cfg.get("print_timer_job_accounted_seconds"), 0.0) + seconds
        )

    def reconcile_print_job(self):
        job_key = print_job_key(self.status)
        if not job_key:
            return
        if self.cfg.get("print_timer_job_key") != job_key:
            self.cfg["print_timer_job_key"] = job_key
            self.cfg["print_timer_job_accounted_seconds"] = 0

        estimated_elapsed = estimate_job_elapsed_seconds(self.status)
        if estimated_elapsed is None:
            return
        accounted = as_float(self.cfg.get("print_timer_job_accounted_seconds"), 0.0)
        if estimated_elapsed > accounted + 1:
            self.add_print_seconds(estimated_elapsed - accounted)

    def apply_status(self, payload):
        with self.data_lock:
            self.status.update(payload)
            state_raw = as_text(self.status.get("gcode_state"), "UNKNOWN").upper()
        self.update_print_timer(active=state_raw in COUNTED_PRINT_STATES)
        if state_raw in COUNTED_PRINT_STATES:
            self.reconcile_print_job()
            self.display["total_hours"] = format_total_hours(self.cfg.get("total_print_seconds", 0))
        elif state_raw in ("FINISH", "FAILED", "IDLE"):
            self.cfg["print_timer_job_key"] = ""
            self.cfg["print_timer_job_accounted_seconds"] = 0
        state = STATUS_LABELS.get(state_raw, state_raw.title())
        progress = max(0, min(100, as_int(self.status.get("mc_percent"), 0)))
        job = self.status.get("subtask_name") or self.status.get("gcode_file") or "--"

        nozzle = as_float(self.status.get("nozzle_temper"), 0)
        nozzle_target = as_float(self.status.get("nozzle_target_temper"), 0)
        bed = as_float(self.status.get("bed_temper"), 0)
        bed_target = as_float(self.status.get("bed_target_temper"), 0)
        chamber = self.status.get("chamber_temper")
        layer = as_int(self.status.get("layer_num"), 0)
        layers = as_int(self.status.get("total_layer_num"), 0)
        wifi = self.status.get("wifi_signal")

        self.display["state"] = state
        self.display["job"] = as_text(job)
        self.display["progress"] = progress
        remaining_minutes = self.status.get("mc_remaining_time")
        self.display["remaining"] = format_minutes(remaining_minutes)
        self.display["finish"] = format_finish_time(remaining_minutes)
        self.display["nozzle"] = f"{nozzle:.0f}/{nozzle_target:.0f}C" if nozzle or nozzle_target else "--"
        self.display["bed"] = f"{bed:.0f}/{bed_target:.0f}C" if bed or bed_target else "--"
        self.display["chamber"] = f"{as_float(chamber):.0f}C" if chamber not in (None, "") else "--"
        self.display["layer"] = f"{layer} / {layers}" if layer or layers else "--"
        self.display["wifi"] = f"{wifi} dBm" if wifi not in (None, "") else "--"
        self.display["ams"] = summarize_ams_humidity(self.status)

        error_bits = []
        if self.status.get("print_error"):
            error_bits.append(f"Print error: {self.status.get('print_error')}")
        if self.status.get("hms"):
            try:
                error_bits.append(f"HMS: {len(self.status.get('hms'))} code(s)")
            except Exception:
                error_bits.append("HMS codes reported")
        self.display["errors"] = " | ".join(error_bits)

        self.last_update = time.strftime("%I:%M:%S %p").lstrip("0")
        self.draw_face()

    def close(self):
        try:
            self.update_print_timer(time.time(), persist=True)
            width = self.root.winfo_width()
            height = self.root.winfo_height()
            if width > 240 and height > 240:
                self.cfg["window_width"] = width
                self.cfg["window_height"] = height
            save_config(self.cfg)
        except Exception:
            pass
        self.stop_web_server()
        self.stop_ftp_publisher()
        self.stop_worker()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    MonitorApp().run()
