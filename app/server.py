#!/usr/bin/env python3
"""Scheduled Print for CC2 — local bridge + dashboard for the Elegoo Centauri Carbon 2 (LAN Only mode).

Morning flow: at the scheduled time (or when the iPhone Shortcut calls /api/morning) it turns the
HomeKit plug on through a Mac Shortcut (only with the "Smart plug" setting on), waits for the CC2 to boot and go idle,
then starts the chosen file from the printer's own storage. One-shot: the schedule turns itself off.
"""
import argparse, base64, datetime, json, re, os, pathlib, random, secrets, subprocess, sys, threading, time, urllib.error, urllib.request, urllib.parse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
try:
    import paho.mqtt.client as mqtt
except ImportError:  # launched by the Desktop .app with system python: switch to the app's venv
    venv = pathlib.Path(__file__).parent / ".venv/bin/python"
    if venv.exists() and pathlib.Path(sys.prefix).resolve() != venv.parent.parent.resolve():
        os.execv(str(venv), [str(venv), *sys.argv])
    raise

HERE = pathlib.Path(__file__).parent
CONFIG_FILE = HERE / "config.json"   # written by install.sh: printer_ip, serial, port


def load_config():
    try:
        c = json.loads(CONFIG_FILE.read_text())
        return c["printer_ip"], c["serial"], int(c.get("port", 8767))
    except (OSError, ValueError, KeyError) as e:
        sys.exit(f"config.json is missing or not valid ({e}). Run install.sh again.")


PRINTER_IP, SN, PORT = load_config()
PREVIEW = False
SCHEDULE_FILE = HERE / "schedule.json"
RUNS_FILE = HERE / "runs.json"
POWER_ON_SHORTCUT = "CC2 On"      # Mac Shortcut that turns the HomeKit plug on (optional)
POWER_OFF_SHORTCUT = "CC2 Off"    # Mac Shortcut that turns it off after a print has cooled (optional)
OFF_NOZZLE_MAX, OFF_BED_MAX, OFF_MIN_WAIT = 50, 40, 120  # cool-down before power off (°C, °C, s)
BOOT_TIMEOUT = 15 * 60            # how long to wait for the CC2 to come online after power on
IDLE_TIMEOUT = 5 * 60             # how long to wait for it to become idle
START_WATCH = 45 * 60             # after start: max time for heating + homing + leveling until it really prints
RETRY_GAP = 5 * 60                # wait this long before a failed scheduled run is tried again
MAX_RETRIES = 2                   # automatic restarts when the start fails (e.g. leveling failed)
STUCK_PAUSE = 3 * 60              # a pause during preparation that nobody asked for = the printer waits on its screen
COOL_BEFORE_CUT = 60              # °C nozzle before cutting the power to clear an error

STATES = {0: "Starting", 1: "Idle", 2: "Printing", 3: "Filament", 4: "Filament", 5: "Auto leveling",
          6: "PID calibration", 7: "Resonance test", 8: "Self-check", 9: "Updating", 10: "Homing",
          11: "File transfer", 12: "Timelapse", 13: "Extruder", 14: "Emergency stop", 15: "Power-loss recovery"}
SUB = {1066: "Preparing", 1045: "Heating nozzle", 1096: "Heating nozzle", 1405: "Heating bed", 1906: "Heating bed",
       2801: "Homing", 2802: "Homing", 2901: "Auto leveling", 2902: "Auto leveling", 2501: "Pausing…",
       2502: "Paused", 2505: "Paused", 2401: "Resuming…", 2075: "Printing", 2077: "Completed",
       2503: "Stopping…", 2504: "Stopped"}


def rtf_to_text(rtf):
    """Plain text of a simple TextEdit RTF (no textutil: it fails when run in the background)."""
    import re
    out, depth, skip, i = [], 0, [], 0
    while i < len(rtf):
        ch = rtf[i]
        if ch == "{":
            depth += 1
            if rtf.startswith("{\\*", i) or re.match(r"\{\\(fonttbl|colortbl|expandedcolortbl|stylesheet|info)", rtf[i:]):
                skip.append(depth)
            i += 1
        elif ch == "}":
            if skip and skip[-1] == depth:
                skip.pop()
            depth -= 1
            i += 1
        elif ch == "\\":
            m = re.match(r"\\([a-zA-Z]+)(-?\d+)? ?|\\'([0-9a-fA-F]{2})|\\(.)", rtf[i:])
            if m.group(1) in ("par", "line") and not skip:
                out.append("\n")
            elif m.group(3) and not skip:
                out.append(bytes.fromhex(m.group(3)).decode("cp1252"))
            elif m.group(4) and m.group(4) in "\\{}" and not skip:
                out.append(m.group(4))
            i += m.end()
        else:
            if not skip and ch not in "\r\n":
                out.append(ch)
            i += 1
    return "".join(out).strip()


def access_code():
    raw = (HERE / "access_code.txt").read_text(errors="replace")
    return rtf_to_text(raw) if raw.lstrip().startswith("{\\rtf") else raw.strip()


def merge(dst, src):
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            merge(dst[k], v)
        else:
            dst[k] = v


class Bridge:
    def __init__(self):
        self.cid = f"1_PC_{random.randint(1000, 9999)}"
        self.rid = self.cid + "_req"
        self.status, self.canvas, self.files, self.attrs = {}, {}, [], {}
        self.registered = False
        self.last_msg = 0
        self.next_id = 0
        self.pending = {}
        self.lock = threading.Lock()
        self.c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=self.cid, protocol=mqtt.MQTTv311)
        self.c.username_pw_set("elegoo", access_code())
        self.c.on_connect = self.on_connect
        self.c.on_message = self.on_message
        self.c.on_disconnect = self.on_disconnect
        self.c.on_connect_fail = lambda *a: self.note("MQTT: connection to the CC2 failed")
        self.c.reconnect_delay_set(2, 30)
        self.last_note = ""

    def note(self, msg):
        if msg != self.last_note:  # log state changes only
            self.last_note = msg
            print(f"[{datetime.datetime.now():%d/%m %H:%M:%S}] {msg}", flush=True)

    def on_disconnect(self, *a):
        self.registered = False
        self.note("MQTT: disconnected")

    def start(self):
        self.c.connect_async(PRINTER_IP, 1883, 60)
        self.c.loop_start()
        threading.Thread(target=self.keepalive, daemon=True).start()

    def on_connect(self, cl, u, f, rc, p=None):
        for t in (f"elegoo/{SN}/{self.rid}/register_response", f"elegoo/{SN}/api_status",
                  f"elegoo/{SN}/{self.cid}/api_response"):
            cl.subscribe(t, 1)
        cl.publish(f"elegoo/{SN}/api_register", json.dumps({"client_id": self.cid, "request_id": self.rid}), qos=1)

    def send(self, method, params=None, wait=0):
        with self.lock:
            self.next_id += 1
            mid = self.next_id
        ev = threading.Event() if wait else None
        if ev:
            self.pending[mid] = [ev, None]
        self.c.publish(f"elegoo/{SN}/{self.cid}/api_request",
                       json.dumps({"id": mid, "method": method, "params": params or {}}), qos=1)
        if ev:
            ev.wait(wait)
            return self.pending.pop(mid, [None, None])[1]

    def refresh_files(self):
        self.send(1044, {"storage_media": "local", "dir": "", "offset": 0, "limit": 200})

    def on_message(self, cl, u, m):
        self.last_msg = time.time()
        try:
            d = json.loads(m.payload)
        except ValueError:
            return
        if m.topic.endswith("register_response"):
            self.registered = d.get("error") == "ok"
            self.note("MQTT: connected to the CC2" if self.registered else f"MQTT: registration rejected {d}")
            if self.registered:
                self.send(1001); self.send(1002); self.send(2005); self.refresh_files()
            return
        res = d.get("result") or {}
        meth = d.get("method")
        if d.get("id") in self.pending:
            self.pending[d["id"]][1] = d
            self.pending[d["id"]][0].set()
        if meth == 1001:
            self.attrs = res
        elif meth == 1002:
            self.status = res
        elif meth == 6000:
            merge(self.status, res)
            if "canvas_info" in res:
                merge(self.canvas, res["canvas_info"])
        elif meth == 2005:
            self.canvas = res.get("canvas_info", {})
        elif meth == 1044 and "file_list" in res:
            self.files = res["file_list"]

    def keepalive(self):
        n = 0
        while True:
            time.sleep(30)
            n += 1
            if self.registered:
                self.c.publish(f"elegoo/{SN}/{self.cid}/api_request", json.dumps({"type": "PING"}), qos=1)
                if n % 4 == 0:
                    self.refresh_files()
                    self.send(2005)
            elif self.c.is_connected():
                self.on_connect(self.c, None, None, 0)

    def snapshot(self):
        ms = self.status.get("machine_status", {})
        ps = self.status.get("print_status", {})
        online = self.registered and time.time() - self.last_msg < 90
        return {
            "online": online, "preview": PREVIEW,
            "name": self.attrs.get("hostname", "CC2"), "firmware": (self.attrs.get("software_version") or {}).get("ota_version"),
            "state": ms.get("status"), "state_text": STATES.get(ms.get("status"), "Unknown") if online else "Offline",
            "sub": ms.get("sub_status"), "sub_text": SUB.get(ms.get("sub_status"), ""), "progress": ms.get("progress"),
            "exceptions": ms.get("exception_status", []),
            "file": ps.get("filename"), "layer": ps.get("current_layer"), "total_layer": ps.get("total_layer"),
            "remaining": ps.get("remaining_time_sec"), "duration": ps.get("print_duration"),
            "nozzle": self.status.get("extruder", {}), "bed": self.status.get("heater_bed", {}),
            "light": (self.status.get("led") or {}).get("status"),
            "canvas": self.canvas, "files": [
                {k: f.get(k) for k in ("filename", "print_time", "layer", "total_filament_used", "color_map", "create_time", "size")}
                for f in self.files],
        }


def load_schedule():
    try:
        return json.loads(SCHEDULE_FILE.read_text())
    except (OSError, ValueError):
        return {"enabled": False, "file": "", "leveling": True, "plate": "B", "time": "09:00"}


def auto_slot_map(color_map, trays):
    """Match each gcode tool to the Canvas tray with the closest colour."""
    def rgb(h):
        h = (h or "#000000").lstrip("#")
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    out = []
    for c in color_map or []:
        best = min(trays, key=lambda t: sum((a - b) ** 2 for a, b in zip(rgb(c.get("color")), rgb(t.get("filament_color")))),
                   default=None)
        if best:
            out.append({"t": c.get("t", 0), "canvas_id": 0, "tray_id": best["tray_id"]})
    return out


def build_start(bridge, sched):
    f = next((x for x in bridge.files if x["filename"] == sched.get("file")), None)
    trays = ((bridge.canvas.get("canvas_list") or [{}])[0]).get("tray_list", [])
    slot_map = auto_slot_map(f.get("color_map") if f else [], trays)
    # slots chosen on the page for this file win over the colour match: {"<t>": tray_id}
    chosen = (sched.get("slots") or {}).get(sched.get("file")) or {}
    have = {t.get("tray_id") for t in trays}
    for m in slot_map:
        tray = chosen.get(str(m["t"]))
        if isinstance(tray, int) and tray in have:
            m["tray_id"] = tray
    return {"storage_media": "local", "filename": sched.get("file"),
            "config": {"delay_video": bool(sched.get("timelapse", False)), "printer_check": bool(sched.get("leveling", True)),
                       "print_layout": sched.get("plate", "A"), "bedlevel_force": False, "slot_map": slot_map}}


def uses_plug(sched=None):
    """The "Smart plug" setting. Off (the default) = the user turns the printer on and off by hand,
    and the app never touches the power."""
    return bool((load_schedule() if sched is None else sched).get("use_plug", False))


def shortcut_exists(name):
    try:
        return name in subprocess.run(["shortcuts", "list"], capture_output=True, text=True, timeout=20).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return False


def run_shortcut(name):
    try:
        return subprocess.run(["shortcuts", "run", name], capture_output=True, text=True, timeout=90).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def add_run(entry):
    try:
        runs = json.loads(RUNS_FILE.read_text())
    except (OSError, ValueError):
        runs = []
    runs = [r for r in runs if r.get("id") != entry["id"]]
    RUNS_FILE.write_text(json.dumps(([entry] + runs)[:20], ensure_ascii=False, indent=1))


def protect_secrets():
    try:
        os.chmod(HERE / "access_code.txt", 0o600)
    except OSError:
        pass


_ts_url = {"v": None, "t": 0}


UPLOAD_DIR = HERE / "uploads"     # temporary copy while it is sent on to the printer
UPLOAD = {}                       # progress of the current upload, shown on the page
SERVER_STARTED = time.time()


def safe_name(name):
    name = os.path.basename(urllib.parse.unquote(name or "")).strip().replace("/", "_")
    return "".join(ch for ch in name if ch.isprintable() and ch not in '\\:*?"<>|')[:200]


def send_to_printer(path, name, bridge):
    """Sends a file to the CC2's own storage over its LAN HTTP upload (PUT /upload, 1 MB chunks).
    All chunks go over ONE kept-alive connection, like Elegoo's own client: the CC2 seems to start a new
    file for every new connection, and it answers 429 when it gets new connections too fast."""
    import hashlib, http.client
    total = path.stat().st_size
    md5 = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            md5.update(chunk)
    UPLOAD.update(stage="printer", sent=0, total=total)
    conn = None
    try:
        conn = http.client.HTTPConnection(PRINTER_IP, 80, timeout=180)
        with open(path, "rb") as f:
            off, busy = 0, 0
            while off < total:
                f.seek(off)
                data = f.read(1 << 20)
                headers = {"Content-Type": "application/octet-stream", "Content-Length": str(len(data)),
                           "Content-Range": f"bytes {off}-{off + len(data) - 1}/{total}",
                           "X-File-Name": urllib.parse.quote(name) if not name.isascii() else name,
                           "X-File-MD5": md5.hexdigest(), "X-Token": access_code(), "Connection": "keep-alive"}
                try:
                    conn.request("PUT", "/upload", body=data, headers=headers)
                    r = conn.getresponse()
                    status, raw = r.status, r.read()
                except (OSError, http.client.HTTPException) as e:   # connection dropped: reopen and resend this chunk
                    conn.close(); conn = http.client.HTTPConnection(PRINTER_IP, 80, timeout=180)
                    status, raw = None, str(e).encode()
                print(f"[upload] {off}/{total} -> {status} {raw[:200]!r}", flush=True)
                if status in (None, 429, 500, 502, 503, 504):
                    busy += 1
                    if busy > 8:
                        raise RuntimeError(f"the CC2 stays busy ({status})")
                    UPLOAD["message"] = f"The CC2 is busy ({status or 'connection'}), retrying…"
                    time.sleep(min(2 ** busy, 30))
                    continue
                busy = 0
                UPLOAD["message"] = ""
                try:
                    reply = json.loads(raw or b"{}")
                except ValueError:
                    reply = {"raw": raw[:200].decode(errors="replace")}
                if status != 200 or reply.get("error_code", 0) != 0:
                    raise RuntimeError(f"the CC2 replied {status} {reply}")
                off += len(data)
                UPLOAD["sent"] = off
        for _ in range(10):   # the CC2 needs a few seconds to index a new file
            bridge.refresh_files()
            if any(f["filename"] == name for f in bridge.files):
                break
            time.sleep(3)
        UPLOAD.update(stage="done", message=f"Uploaded: {name}", at=time.time())
        print(f"[upload] {name} ({total} bytes) ok", flush=True)
    except Exception as e:
        UPLOAD.update(stage="error", message=f"Upload failed: {e}", at=time.time())
        print(f"[upload] {name} failed: {e}", flush=True)
    finally:
        if conn:
            conn.close()
        path.unlink(missing_ok=True)


def tailnet_url():
    """https address of this Mac inside the tailnet (from the Tailscale app), cached for 10 min."""
    if time.time() - _ts_url["t"] > 600:
        _ts_url["t"] = time.time()
        try:
            out = subprocess.run(["/Applications/Tailscale.app/Contents/MacOS/Tailscale", "status", "--json"],
                                 capture_output=True, text=True, timeout=10).stdout
            name = json.loads(out)["Self"]["DNSName"].rstrip(".")
            _ts_url["v"] = f"https://{name}/" if name else None
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            _ts_url["v"] = None
    return _ts_url["v"]


def save_schedule(sched):
    tmp = SCHEDULE_FILE.with_suffix(f".{threading.get_ident()}.tmp")   # replace in one step: nobody reads a half-written file
    tmp.write_text(json.dumps(sched, ensure_ascii=False, indent=1))
    os.replace(tmp, SCHEDULE_FILE)


class Runner:
    """Runs the morning sequence once, logging every step to runs.json."""

    def __init__(self, bridge):
        self.b = bridge
        self.lock = threading.Lock()
        self.current = None
        self.user_took_over = False
        self.armed = None         # armed_at of the schedule this run belongs to, until the printer accepts the start
        self.no_answer = False    # the last run failed because the printer was not reachable
        self.ended_at = 0

    def runs(self):
        try:
            return json.loads(RUNS_FILE.read_text())
        except (OSError, ValueError):
            return []

    def _log(self, msg, ok=None):
        stamp = datetime.datetime.now().strftime("%H:%M:%S")
        self.current["steps"].append({"t": stamp, "msg": msg, "ok": ok})
        print(f"[run {stamp}] {msg}", flush=True)
        self._save()

    def _save(self):
        add_run(self.current)

    def trigger(self, reason):
        if not self.lock.acquire(blocking=False):
            return False
        threading.Thread(target=self._run, args=(reason,), daemon=True).start()
        return True

    def _wait(self, cond, timeout, every=3):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return True
            time.sleep(every)
        return False

    def _cancelled(self):
        """True when the user turned the schedule off, or changed its file or time, while this run was waiting."""
        if self.armed is None:
            return False
        cur = load_schedule()
        return not cur.get("enabled") or cur.get("armed_at", 0) != self.armed

    def _log_cancelled(self):
        self._log("The schedule was turned off or changed: nothing was started.")
        self.current["result"] = "skipped"

    def _run(self, reason):
        sched = load_schedule()
        self.armed = sched.get("armed_at", 0) if sched.get("enabled") else None
        self.no_answer = False
        self.current = {"id": int(time.time()), "when": datetime.datetime.now().strftime("%d/%m %H:%M"),
                        "reason": reason, "file": sched.get("file"), "result": "running", "steps": []}
        try:
            self._sequence(sched)
        except Exception as e:  # never leave a run hanging
            self._log(f"Error: {e}", False)
            self.current["result"] = "failed"
        finally:
            if self.current["result"] == "running":
                self.current["result"] = "failed"
            self._save()
            self.ended_at = time.time()
            self.lock.release()

    def _power_and_ready(self, sched):
        """Plug on, wait for the CC2 to answer and be idle without errors. True when ready."""
        b = self.b
        if not uses_plug(sched):
            if not b.registered:
                self._log("The printer is not connected. Turn it on by hand (the Smart plug setting is off).")
        elif shortcut_exists(POWER_ON_SHORTCUT):
            ok = run_shortcut(POWER_ON_SHORTCUT)
            self._log(f"Plug: ran the Shortcut “{POWER_ON_SHORTCUT}”" + ("" if ok else " (failed)"), ok)
        else:
            self._log(f"No Shortcut “{POWER_ON_SHORTCUT}” on the Mac; assuming the iPhone turns the plug on.")
        t0 = time.time()
        self._log("Waiting for the CC2 to connect…")
        def fresh():
            if self._cancelled():
                return True
            if not b.registered:
                return False
            r = b.send(1002, wait=5)
            return bool(r and (r.get("result") or {}).get("machine_status")) and time.time() > t0
        if not self._wait(fresh, BOOT_TIMEOUT, every=5):
            self.no_answer = True
            self._log(f"The CC2 did not connect within {BOOT_TIMEOUT // 60} minutes.", False); return False
        if self._cancelled():
            return False
        self._log(f"Connected (after {int(time.time() - t0)} s).", True)
        idle = self._wait(lambda: self.state().get("status") == 1 or self._cancelled(), IDLE_TIMEOUT)
        if self._cancelled():
            return False
        if not idle:
            st = self.state().get("status")
            self._log(f"Not idle (state {STATES.get(st, st)}).", False); return False
        if self.state().get("exception_status"):
            self._log(f"The CC2 reports error {self.state()['exception_status']}.", False); return False
        self._log("Idle, no errors.", True)
        return True

    def state(self):
        return self.b.status.get("machine_status", {})

    def _send_start(self, sched):
        b = self.b
        r = b.send(1044, {"storage_media": "local", "dir": "", "offset": 0, "limit": 200}, wait=8)
        files = ((r or {}).get("result") or {}).get("file_list")
        if files is not None:
            b.files = files
        if not any(f["filename"] == sched["file"] for f in b.files):
            self._log("The file is no longer on the printer. Cancelled.", False); return None
        c = b.send(2005, wait=8)
        if c and (c.get("result") or {}).get("canvas_info"):
            b.canvas = c["result"]["canvas_info"]
        params = build_start(b, sched)
        trays = ((b.canvas.get("canvas_list") or [{}])[0]).get("tray_list", [])
        tray = {t["tray_id"]: t for t in trays}
        cmap = ", ".join(f"T{m['t']}→tray {m['tray_id'] + 1} ({tray.get(m['tray_id'], {}).get('filament_color', '?')})"
                         for m in params["config"]["slot_map"])
        self._log(f"Sending start · plate {params['config']['print_layout']} · {cmap or 'no Canvas'}")
        r = b.send(1020, params, wait=10)
        res = (r or {}).get("result") or {}
        if not r or res.get("error_code", 1) != 0:
            self._log(f"The CC2 did not accept the start: {res or 'no reply'}", False); return False
        return True

    def _watch_start(self):
        """After start: wait until the CC2 really prints (sub 2075 / layer ≥ 1).
        Returns "ok", "user" (someone paused/stopped it by hand) or a failure text."""
        self.user_took_over = False
        t0 = time.time()
        if not self._wait(lambda: self.state().get("status") == 2, 60):
            return "it did not enter printing within 1 minute"
        self._log("Preparing (heating / homing / leveling)…")
        last, paused_at, err_at = None, None, None
        while time.time() - t0 < START_WATCH:
            time.sleep(3)
            if self.user_took_over:
                return "user"
            ms = self.state()
            st, sub, exc = ms.get("status"), ms.get("sub_status"), ms.get("exception_status") or []
            layer = (self.b.status.get("print_status") or {}).get("current_layer") or 0
            sig = (st, sub, tuple(exc))
            if sig != last:   # keep a trace: it tells us later what a failure looks like on this printer
                print(f"[watch] status={st} sub={sub} exc={exc} layer={layer}", flush=True)
                if exc or (sub not in SUB and sub not in (0, None)):
                    self._log(f"State {st} · sub-state {sub} · errors {exc or '—'}")
                last = sig
            if st == 2 and (sub == 2075 or layer >= 1):
                return "ok"
            if st == 1:
                return "it went back to idle without printing"
            if st == 2 and sub in (2503, 2504):
                return "it stopped by itself"
            if st not in (1, 2):
                return f"it entered state {STATES.get(st, st)}"
            if exc:
                err_at = err_at or time.time()
                if time.time() - err_at > 30:
                    return f"error {exc}"
            else:
                err_at = None
            if sub in (2501, 2502, 2505):
                paused_at = paused_at or time.time()
                if time.time() - paused_at > STUCK_PAUSE:
                    return "it is paused and waiting on its screen"
            else:
                paused_at = None
        return f"it did not start printing within {START_WATCH // 60} minutes"

    def _clear(self, sched):
        """Bring the CC2 back to idle without errors: stop the task; if that is not enough, power-cycle."""
        b = self.b
        if self.state().get("status") != 1:
            self._log("Sending stop to clear the job…")
            b.send(1022, wait=8)
        if self._wait(lambda: self.state().get("status") == 1 and not self.state().get("exception_status"), 4 * 60):
            self._log("Cleared, it is idle.", True)
            time.sleep(20)
            return True
        if not uses_plug(sched):
            self._log("The error did not clear. Check the printer's screen; you may need to turn it off and on.", False)
            return False
        if not (shortcut_exists(POWER_OFF_SHORTCUT) and shortcut_exists(POWER_ON_SHORTCUT)):
            self._log("The error did not clear and the Shortcuts to power-cycle the plug are missing.", False)
            return False
        self._log(f"The error did not clear. Waiting for the nozzle to drop below {COOL_BEFORE_CUT}°, then power-cycling the plug…")
        self._wait(lambda: (b.status.get("extruder") or {}).get("temperature", 999) <= COOL_BEFORE_CUT, 15 * 60, every=10)
        ok = run_shortcut(POWER_OFF_SHORTCUT)
        self._log(f"Plug off (“{POWER_OFF_SHORTCUT}”)" + ("" if ok else " (failed)"), ok)
        b.registered = False
        time.sleep(30)
        return self._power_and_ready(sched)

    def _sequence(self, sched):
        if not sched.get("file"):
            self._log("No file selected.", False); return
        self._log(f"Starting: {sched['file']}")
        if not self._power_and_ready(sched):
            if self._cancelled():
                return self._log_cancelled()
            self._log("Cancelled.", False); return
        for attempt in range(MAX_RETRIES + 1):
            if attempt:
                self._log(f"New attempt {attempt + 1}/{MAX_RETRIES + 1}…")
            if self._cancelled():      # last look before the printer starts to move
                return self._log_cancelled()
            started = self._send_start(sched)
            if started is None:
                return
            if started:
                if attempt == 0 or self.armed is not None:   # one-shot: turn the schedule off once the CC2 accepted it
                    self.armed = None
                    cur = load_schedule()
                    cur["enabled"] = False
                    cur["last_run"] = datetime.date.today().isoformat()
                    save_schedule(cur)
                result = self._watch_start()
                if result == "ok":
                    self._log("Printing normally ✓" + (f" (after {attempt + 1} attempts)" if attempt else ""), True)
                    self.current["result"] = "ok"
                    return
                if result == "user":
                    self._log("You pressed pause/stop yourself; no longer watching.")
                    self.current["result"] = "ok"
                    return
                self._log(f"The start failed: {result}.", False)
            if attempt == MAX_RETRIES:
                break
            if not self._clear(sched):
                break
        self._log("It did not start after all attempts. The printer stays on so you can see what happened.", False)


VIDEO_DIR = pathlib.Path.home() / "Movies" / "CC2 Timelapse"   # finished timelapse videos land here
VIDEOS_FILE = HERE / "videos.json"                              # which printer tasks were already downloaded
VIDEO = {"busy": False, "message": "", "waiting": False}        # shown on the page
VIDEO_FAILS = {}                                                # task_id -> failed attempts (give up after 3)


def load_videos():
    try:
        return json.loads(VIDEOS_FILE.read_text())
    except (OSError, ValueError):
        return {}


def video_url(path):
    """Files on the CC2 are fetched with GET /download?X-Token=<access code>&file_name=<path>."""
    return f"http://{PRINTER_IP}/download?" + urllib.parse.urlencode({"X-Token": access_code(), "file_name": path})


def render_video(bridge, frames):
    """After a timelapse print the CC2 keeps only the photos (picture/<name><time>). MQTT 1051 {"url": ...} makes
    the MP4 (video/<name><time>.mp4); the printer shows state 12 while it works, usually under a minute."""
    r = bridge.send(1051, {"url": frames}, wait=10)
    res = (r or {}).get("result") or {}
    if res.get("error_code") != 0 or not res.get("url"):
        raise RuntimeError(f"the CC2 did not make the video: {res or 'no reply'}")
    time.sleep(5)
    for _ in range(120):                      # up to 10 min
        if bridge.status.get("machine_status", {}).get("status") != 12:
            break
        time.sleep(5)
    return res["url"]


def fetch_videos(bridge):
    """Downloads every timelapse video the CC2 has finished and that is not on the Mac yet. Returns how many
    tasks still have a video that is being made (so the plug is not turned off before it is saved)."""
    r = bridge.send(1036, {"offset": 0, "limit": 100}, wait=10)
    tasks = ((r or {}).get("result") or {}).get("history_task_list")
    if tasks is None:
        return None
    done, pending = load_videos(), 0
    for t in tasks:
        tid, url, size = t.get("task_id"), t.get("time_lapse_video_url") or "", t.get("time_lapse_video_size") or 0
        if tid in done or VIDEO_FAILS.get(tid, 0) >= 3:
            continue
        if t.get("time_lapse_video_status") and not url:
            pending += 1          # the printer is still putting the video together
            continue
        if not url:
            continue
        if not url.lower().endswith(".mp4"):
            if bridge.status.get("machine_status", {}).get("status") != 1:
                pending += 1          # the video can only be made while the printer is idle
                continue
            VIDEO.update(busy=True, message="The CC2 is making the timelapse video…")
            try:
                url = render_video(bridge, url)
            except Exception as e:
                VIDEO.update(busy=False, message=f"Timelapse: {e}")
                print(f"[video] render failed for {t.get('time_lapse_video_url')}: {e}", flush=True)
                VIDEO_FAILS[tid] = VIDEO_FAILS.get(tid, 0) + 1
                pending += 1
                continue
        name = os.path.splitext(os.path.basename(url.split("?")[0]))[0] or tid
        when = datetime.datetime.fromtimestamp(t.get("begin_time") or time.time()).strftime("%Y-%m-%d %H.%M")
        title = re.sub(r"^ECC2_0\.4_|_Elegoo .*$|\.gcode$", "", t.get("task_name") or name)
        ext = os.path.splitext(url.split("?")[0])[1] or ".mp4"
        VIDEO_DIR.mkdir(parents=True, exist_ok=True)
        out = VIDEO_DIR / safe_name(f"{when} {title}{ext}")
        tmp = out.with_suffix(out.suffix + ".part")
        VIDEO.update(busy=True, message=f"Downloading timelapse: {title}…")
        try:
            with urllib.request.urlopen(video_url(url), timeout=60) as resp, open(tmp, "wb") as f:
                for chunk in iter(lambda: resp.read(1 << 20), b""):
                    f.write(chunk)
            got = tmp.stat().st_size
            if got < 1000 or (size and got < size * 0.98):
                raise RuntimeError(f"got {got} bytes, expected {size}")
            tmp.rename(out)
            done[tid] = {"file": out.name, "size": got, "at": time.time(), "task": t.get("task_name")}
            VIDEOS_FILE.write_text(json.dumps(done, ensure_ascii=False, indent=1))
            VIDEO["message"] = f"Timelapse saved: {out.name}"
            print(f"[video] saved {out} ({got} bytes) from {url}", flush=True)
        except Exception as e:
            tmp.unlink(missing_ok=True)
            VIDEO["message"] = f"Timelapse download failed: {e}"
            print(f"[video] {url} failed: {e}  task={json.dumps(t)[:400]}", flush=True)
            VIDEO_FAILS[tid] = VIDEO_FAILS.get(tid, 0) + 1
            pending += 1
        finally:
            VIDEO["busy"] = False
    return pending


def video_loop(bridge):
    while True:
        time.sleep(120)
        try:
            ms = bridge.status.get("machine_status", {})
            if bridge.registered and ms.get("status") in (1, 12):   # idle or composing: never while printing
                p = fetch_videos(bridge)
                VIDEO["waiting"] = bool(p)
        except Exception as e:
            print("video:", e, flush=True)


def scheduler_loop(runner):
    """Fires the daily run at schedule.time and the one-off test at schedule.test_at."""
    while True:
        time.sleep(10)
        try:
            s = load_schedule()
            now = datetime.datetime.now()
            if s.get("test_at") and time.time() >= s["test_at"]:
                s.pop("test_at"); save_schedule(s)
                runner.trigger("Test")
                continue
            if not runner.no_answer and s.get("armed_at", 0) < runner.ended_at and time.time() - runner.ended_at < RETRY_GAP:
                continue       # the last run failed (e.g. the file is missing): do not try again every few seconds
            if s.get("enabled") and s.get("file") and s.get("time") and s.get("last_run") != now.date().isoformat():
                hh, mm = map(int, s["time"].split(":"))
                due = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
                # A schedule set after today's time is for tomorrow: never start at once on a full plate.
                if due.timestamp() > s.get("armed_at", 0) and due <= now <= due + datetime.timedelta(hours=2):
                    runner.trigger("Schedule " + s["time"])
        except Exception as e:
            print("scheduler:", e, flush=True)


def monitor_loop(bridge, runner):
    """Keeps the Mac awake while something is armed, and powers the CC2 off after a print has cooled."""
    caff = None
    # Remembered in a file, so a restart of this program between the end of a print and the cool-down
    # does not forget that the plug still has to be turned off.
    PF = HERE / "power_state.json"
    try:
        ps = json.loads(PF.read_text())
    except (OSError, ValueError):
        ps = {}
    was_printing, finished_at = bool(ps.get("was_printing")), ps.get("finished_at")
    last_saved = (was_printing, finished_at)
    while True:
        time.sleep(15)
        try:
            s = load_schedule()
            ms = bridge.status.get("machine_status", {})
            online = bridge.registered and time.time() - bridge.last_msg < 90
            printing = online and ms.get("status") == 2

            # --- power off after the print ---
            if runner.lock.locked():          # a run is starting / retrying: never power off now
                was_printing, finished_at = False, None
            elif printing:
                was_printing, finished_at = True, None
            elif was_printing and online and ms.get("status") == 1:
                was_printing, finished_at = False, time.time()
            if finished_at and not (uses_plug(s) and s.get("auto_off", True)):
                finished_at = None
            if finished_at and online and time.time() - finished_at >= OFF_MIN_WAIT:
                noz = (bridge.status.get("extruder") or {}).get("temperature", 999)
                bed = (bridge.status.get("heater_bed") or {}).get("temperature", 999)
                pending = fetch_videos(bridge) if noz <= OFF_NOZZLE_MAX and bed <= OFF_BED_MAX else 0
                if pending and time.time() - finished_at < 20 * 60:
                    pass   # a timelapse is still being made or downloaded: keep the power on (max 20 min)
                elif noz <= OFF_NOZZLE_MAX and bed <= OFF_BED_MAX:
                    finished_at = None
                    entry = {"id": int(time.time()), "when": datetime.datetime.now().strftime("%d/%m %H:%M"),
                             "reason": "Power off", "file": "", "steps": []}
                    stamp = datetime.datetime.now().strftime("%H:%M:%S")
                    if shortcut_exists(POWER_OFF_SHORTCUT):
                        ok = run_shortcut(POWER_OFF_SHORTCUT)
                        entry["steps"].append({"t": stamp, "ok": ok, "msg": f"Cooled ({round(noz)}° / {round(bed)}°), ran “{POWER_OFF_SHORTCUT}”" + ("" if ok else " (failed)")})
                        entry["result"] = "ok" if ok else "failed"
                    else:
                        entry["steps"].append({"t": stamp, "ok": None, "msg": f"Cooled, but there is no Shortcut “{POWER_OFF_SHORTCUT}” on the Mac: the plug stays on."})
                        entry["result"] = "skipped"
                    add_run(entry)
            if (was_printing, finished_at) != last_saved:
                last_saved = (was_printing, finished_at)
                PF.write_text(json.dumps({"was_printing": was_printing, "finished_at": finished_at}))
            # --- keep the Mac awake (no sudo: a caffeinate assertion, on AC power) ---
            need = bool((s.get("enabled") and s.get("file")) or s.get("test_at") or runner.lock.locked()
                        or printing or finished_at)
            if need and (caff is None or caff.poll() is not None):
                caff = subprocess.Popen(["caffeinate", "-i", "-s", "-w", str(os.getpid())])
            elif not need and caff is not None:
                caff.terminate(); caff = None
            H.awake = need
            if time.time() - H.shortcuts_at > 60:
                H.shortcuts = {n for n in (POWER_ON_SHORTCUT, POWER_OFF_SHORTCUT) if shortcut_exists(n)}
                H.shortcuts_at = time.time()
        except Exception as e:
            print("monitor:", e, flush=True)


class H(BaseHTTPRequestHandler):
    awake = False
    shortcuts = set()
    shortcuts_at = 0
    runner: "Runner" = None
    bridge: Bridge = None

    def log_message(self, *a):
        pass

    def via_proxy(self):
        """True when the request came through `tailscale serve` (phone / Shortcut), not from this Mac."""
        return any(h in self.headers for h in ("Tailscale-User-Login", "X-Forwarded-For", "Forwarded"))

    def j(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def upload(self, u):
        name = safe_name((urllib.parse.parse_qs(u.query).get("name") or [""])[0])
        n = int(self.headers.get("Content-Length") or 0)
        if not name.lower().endswith((".gcode", ".3mf")):
            return self.j({"ok": False, "message": "Only .gcode or .3mf files."}, 400)
        if not n:
            return self.j({"ok": False, "message": "Empty file."}, 400)
        if UPLOAD.get("stage") in ("receiving", "printer"):
            return self.j({"ok": False, "message": "Another upload is in progress."}, 409)
        if not self.bridge.registered:
            return self.j({"ok": False, "message": "The CC2 is not connected."}, 503)
        UPLOAD.clear(); UPLOAD.update(stage="receiving", name=name, sent=0, total=n, message="")
        UPLOAD_DIR.mkdir(exist_ok=True)
        tmp = UPLOAD_DIR / f"{int(time.time())}.part"
        try:
            with open(tmp, "wb") as f:
                left = n
                while left:
                    chunk = self.rfile.read(min(left, 1 << 20))
                    if not chunk:
                        raise IOError("connection closed")
                    f.write(chunk); left -= len(chunk)
        except Exception as e:
            tmp.unlink(missing_ok=True)
            UPLOAD.update(stage="error", message=f"Upload failed: {e}")
            return self.j({"ok": False, "message": UPLOAD["message"]}, 400)
        threading.Thread(target=send_to_printer, args=(tmp, name, self.bridge), daemon=True).start()
        self.j({"ok": True, "message": "Received, sending to the CC2…"})

    def allowed(self):
        """Refuse requests that another website makes through the browser (there is no password on this page)."""
        host = self.headers.get("Host", "")
        name = host.rsplit(":", 1)[0].lower()
        ok = name in ("127.0.0.1", "localhost") or name.endswith(".ts.net")
        origin = self.headers.get("Origin")
        if ok and self.command == "POST" and origin:
            ok = urllib.parse.urlparse(origin).netloc in (host, self.headers.get("X-Forwarded-Host"))
        if not ok:
            self.close_connection = True
            self.j({"ok": False, "message": "Request refused."}, 403)
        return ok

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def do_GET(self):
        if not self.allowed():
            return
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            b = (HERE / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")   # always load the newest page (Safari kept old ones)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif u.path.startswith("/static/"):   # icons and photos next to index.html (static/<name>, no sub-folders)
            f = HERE / "static" / os.path.basename(u.path)
            types = {".png": "image/png", ".jpg": "image/jpeg", ".svg": "image/svg+xml", ".webp": "image/webp"}
            if not f.is_file() or f.suffix not in types:
                return self.j({"error": "not found"}, 404)
            b = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", types[f.suffix])
            self.send_header("Cache-Control", "max-age=86400")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif u.path.startswith("/videos/"):   # saved timelapse videos, with Range support (iPhone video player needs it)
            f = VIDEO_DIR / os.path.basename(urllib.parse.unquote(u.path))
            if not f.is_file():
                return self.j({"error": "not found"}, 404)
            size = f.stat().st_size
            start, end = 0, size - 1
            rng = self.headers.get("Range", "")
            if rng.startswith("bytes="):
                a, _, b = rng[6:].split(",")[0].partition("-")
                if a:
                    start, end = int(a), int(b) if b else size - 1
                elif b:
                    start = max(0, size - int(b))
                end = min(end, size - 1)
            self.send_response(206 if rng else 200)
            self.send_header("Content-Type", "video/mp4" if f.suffix.lower() == ".mp4" else "application/octet-stream")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if rng:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            with open(f, "rb") as fh:
                fh.seek(start)
                left = end - start + 1
                try:
                    while left > 0:
                        chunk = fh.read(min(left, 1 << 20))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        left -= len(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    pass
        elif u.path == "/api/state":
            s = self.bridge.snapshot()
            s["schedule"] = load_schedule()
            s["runs"] = self.runner.runs()[:5]
            s["running"] = self.runner.lock.locked()
            s["power_shortcut"] = POWER_ON_SHORTCUT
            s["off_shortcut"] = POWER_OFF_SHORTCUT
            s["awake"] = self.awake
            s["shortcuts"] = sorted(self.shortcuts)
            s["on_ac"] = "AC Power" in subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True).stdout
            s["remote"] = self.via_proxy()
            s["upload"] = UPLOAD
            s["video"] = VIDEO
            s["videos"] = sorted(load_videos().values(), key=lambda v: -v.get("at", 0))[:10]
            s["server_started"] = SERVER_STARTED   # the page reconnects the camera when this changes
            if not self.via_proxy():  # setup card only on the Mac itself
                s["local"] = True
                s["phone_url"] = tailnet_url()
            self.j(s)
        elif u.path == "/api/thumb":
            name = (q.get("f") or [""])[0]
            r = self.bridge.send(1045, {"storage_media": "local", "file_name": name}, wait=6)
            data = ((r or {}).get("result") or {}).get("thumbnail")
            if not data:
                return self.j({"error": "no thumbnail"}, 404)
            b = base64.b64decode(data)
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Cache-Control", "max-age=86400")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif u.path == "/camera":
            try:
                src = urllib.request.urlopen(f"http://{PRINTER_IP}:8080/", timeout=8)
            except OSError:
                return self.j({"error": "camera offline"}, 502)
            self.send_response(200)
            self.send_header("Content-Type", src.headers.get("Content-Type", "multipart/x-mixed-replace; boundary=frame"))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                while True:
                    chunk = src.read(16384)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                src.close()
        else:
            self.j({"error": "not found"}, 404)

    def do_POST(self):
        if not self.allowed():
            return
        u = urllib.parse.urlparse(self.path)
        if u.path == "/api/upload":
            return self.upload(u)
        if u.path == "/api/schedule":
            cur = load_schedule()
            body = self.body()
            if {"enabled", "file", "time"} & set(body):
                cur["armed_at"] = time.time()
            cur.update({k: v for k, v in body.items() if k in ("enabled", "file", "leveling", "plate", "time", "auto_off", "timelapse", "slots", "use_plug")})
            if cur.get("enabled"):
                cur.pop("last_run", None)  # re-arming means: run at the next occurrence
            save_schedule(cur)
            self.j({"ok": True, "schedule": cur})
        elif u.path == "/api/test":
            cur = load_schedule()
            b = self.body()
            if b.get("cancel"):
                cur.pop("test_at", None)
            else:
                if not cur.get("file"):
                    return self.j({"ok": False, "message": "Choose a file first."}, 400)
                cur["test_at"] = time.time() + 60 * float(b.get("minutes", 2))
            save_schedule(cur)
            self.j({"ok": True, "schedule": cur})
        elif u.path in ("/api/start", "/api/pause", "/api/stop", "/api/resume"):
            if not self.bridge.registered:
                return self.j({"ok": False, "message": "The CC2 is not connected."}, 503)
            b = self.body()
            if u.path == "/api/start":
                if self.bridge.status.get("machine_status", {}).get("status") != 1:
                    return self.j({"ok": False, "message": "The CC2 is not idle."}, 409)
                sched = load_schedule()
                sched.update({k: b[k] for k in ("file", "plate", "leveling", "timelapse") if k in b})
                if not any(f["filename"] == sched.get("file") for f in self.bridge.files):
                    return self.j({"ok": False, "message": "The file was not found on the printer."}, 404)
                method, params = 1020, build_start(self.bridge, sched)
            else:
                method, params = {"/api/pause": 1021, "/api/stop": 1022, "/api/resume": 1023}[u.path], {}
                self.runner.user_took_over = True
            r = self.bridge.send(method, params, wait=8)
            res = (r or {}).get("result") or {}
            ok = r is not None and res.get("error_code", 0) == 0
            names = {1020: "Started", 1021: "Pause", 1022: "Stopped", 1023: "Resume"}
            if r is None and method in (1021, 1022, 1023):
                msg = f"{names[method]}: sent. It will happen once the CC2 finishes preparing (homing / leveling)."
                ok = True
            else:
                msg = names[method] if ok else f"The CC2 replied: {res or 'no reply'}"
            self.j({"ok": ok, "queued": r is None, "sent": {"method": method, "params": params}, "reply": r, "message": msg})
        elif u.path == "/api/power":   # the on/off button on the page (the page asks twice first)
            on = bool(self.body().get("on"))
            if not uses_plug():
                return self.j({"ok": False, "message": "The Smart plug setting is off: use the printer's own switch."}, 409)
            if not on and (self.runner.lock.locked() or self.bridge.status.get("machine_status", {}).get("status") == 2
                           and self.bridge.registered):
                return self.j({"ok": False, "message": "It is printing or starting: stop it first."}, 409)
            name = POWER_ON_SHORTCUT if on else POWER_OFF_SHORTCUT
            if not shortcut_exists(name):
                return self.j({"ok": False, "message": f"There is no Shortcut “{name}” on the Mac."}, 404)
            ok = run_shortcut(name)
            add_run({"id": int(time.time()), "when": datetime.datetime.now().strftime("%d/%m %H:%M"),
                     "reason": "Power on" if on else "Power off", "file": "", "result": "ok" if ok else "failed",
                     "steps": [{"t": datetime.datetime.now().strftime("%H:%M:%S"), "ok": ok,
                                "msg": f"From the page: ran “{name}”" + ("" if ok else " (failed)")}]})
            self.j({"ok": ok, "message": ("Turning on… it takes about a minute." if on else "Turned off.") if ok else f"“{name}” failed."})
        elif u.path == "/api/morning":
            self.morning()
        else:
            self.j({"error": "not found"}, 404)

    def morning(self):
        """Called by the iPhone Shortcut (after it turns the plug on) or by hand."""
        sched = load_schedule()
        if not sched.get("enabled") or not sched.get("file"):
            return self.j({"ok": True, "action": "none", "message": "No print is scheduled."})
        if sched.get("last_run") == datetime.date.today().isoformat():
            return self.j({"ok": True, "action": "none", "message": "Today's print has already run."})
        started = self.runner.trigger("Shortcut")
        self.j({"ok": True, "action": "started" if started else "already_running",
                "message": "Started: waiting for the CC2, then sending start." if started else "Already running."})


def check():
    """Used by install.sh: can we reach the printer with this address, serial number and access code?"""
    b = Bridge()
    refused = []
    connected = b.on_connect
    def on_connect(cl, u, f, rc, p=None):
        if getattr(rc, "is_failure", False):
            refused.append(str(rc))
        else:
            connected(cl, u, f, rc, p)
    b.c.on_connect = on_connect
    b.start()
    end = time.time() + 15
    while time.time() < end and not b.registered:
        time.sleep(0.3)
    if b.registered:
        print("Connected to the printer.")
    elif refused:
        print(f"The printer refused the connection ({refused[0]}): check the access code.")
    elif b.c.is_connected():
        print("The printer answers but did not accept the app: check the serial number, and close ElegooSlicer.")
    else:
        print("No answer: check that the printer is on, in LAN Only mode, and that the IP address is right.")
    ok = b.registered
    b.c.disconnect()
    b.c.loop_stop()
    sys.stdout.flush()
    os._exit(0 if ok else 1)   # background threads are still running: leave without waiting for them


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="only test the connection to the printer")
    if ap.parse_args().check:
        check()
    protect_secrets()
    # 127.0.0.1 = only this Mac; a phone comes in through `tailscale serve`. Fails here if already running.
    httpd = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    (HERE / "server.pid").write_text(str(os.getpid()))
    H.bridge = Bridge()
    H.bridge.start()
    H.runner = Runner(H.bridge)
    threading.Thread(target=scheduler_loop, args=(H.runner,), daemon=True).start()
    threading.Thread(target=monitor_loop, args=(H.bridge, H.runner), daemon=True).start()
    threading.Thread(target=video_loop, args=(H.bridge,), daemon=True).start()
    print(f"Scheduled Print for CC2 on http://127.0.0.1:{PORT}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
