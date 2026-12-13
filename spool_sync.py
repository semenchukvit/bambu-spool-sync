#!/usr/bin/env python3
"""Bambu spool sync: keep the remaining weight in Bambu's Filament Library
up to date for spools that Bambu itself does not track (third-party spools,
AMS Lite).

How it works
  * Listens to the printer over Bambu's cloud MQTT. When a print finishes or
    is stopped, it reads that print from the cloud print history, which lists
    the grams used per AMS slot.
  * For each slot it finds the Filament Library spool bound to that printer
    and slot (the binding you make in Bambu Handy when you pick a spool from
    the library), checks that colour and material match the print, and writes
    the new remaining weight back to the library. Bambu Handy and Bambu
    Studio then show it.
  * Every print is handled once (kept in state.json). After a lost
    connection or a restart it catches up from the print history.
  * Stopped prints are charged only for the part that was printed, using
    the progress the printer reported when it stopped.

Commands
  login            sign in to Bambu (email code) and save the token
  telegram         set up Telegram notifications
  simulate [N]     show what would be deducted for the last N prints; writes nothing
  run              the service (use --dry-run to only report, never write)

The Bambu cloud API is unofficial; endpoints come from Bambu Studio and
community tools (bambu-cli, bambu-filament-manager, ha-bambulab).
"""

import argparse
import getpass
import json
import logging
import math
import os
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.bambulab.com"
MQTT_HOST = "us.mqtt.bambulab.com"
FIL = "/v1/design-user-service/my/filament/v2"
UA = "bambu-spool-sync/1.0"
DATA = os.environ.get("SPOOL_SYNC_DATA", os.path.expanduser("~/.bambu-spool-sync"))

TASK_OK = 2          # status seen on finished prints
FINAL_WAIT_S = 45    # history lags a little behind the MQTT "finished" event
RETRY_FOR_S = 900    # keep looking for a just-finished print this long
CATCHUP_EVERY_S = 1800

log = logging.getLogger("spool-sync")


# ---------------------------------------------------------------- storage --

def _path(name):
    os.makedirs(DATA, mode=0o700, exist_ok=True)
    return os.path.join(DATA, name)


def load(name, default):
    try:
        with open(_path(name)) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return default


def save(name, obj):
    p = _path(name)
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


# ------------------------------------------------------------------- http --

class HttpError(Exception):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {str(body)[:200]}")
        self.status = status


def http(method, url, token=None, body=None, timeout=20):
    headers = {"User-Agent": UA, "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode()
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        try:
            raise HttpError(e.code, json.loads(raw)) from None
        except ValueError:
            raise HttpError(e.code, raw) from None


# ----------------------------------------------------------------- notify --

def notify(text):
    log.info("notify: %s", text)
    cfg = load("telegram.json", {})
    if not cfg.get("token") or not cfg.get("chat_id"):
        return
    try:
        http("POST", f"https://api.telegram.org/bot{cfg['token']}/sendMessage",
             body={"chat_id": cfg["chat_id"], "text": text})
    except Exception as e:  # noqa: BLE001 - a failed notification must never stop the sync
        log.warning("telegram failed: %s", e)


# ------------------------------------------------------------------ bambu --

class Bambu:
    def __init__(self):
        self.auth = load("auth.json", {})
        if not self.auth.get("token"):
            sys.exit("Not signed in. Run:  python3 spool_sync.py login")
        self.lock = threading.Lock()

    @property
    def token(self):
        return self.auth["token"]

    def call(self, method, path, body=None):
        try:
            return http(method, API + path, self.token, body)
        except HttpError as e:
            if e.status != 401 or not self.refresh():
                raise
            return http(method, API + path, self.token, body)

    def refresh(self):
        """Try the refresh token. Returns True if a new access token was saved."""
        rt = self.auth.get("refreshToken")
        if not rt:
            return False
        try:
            d = http("POST", API + "/v1/user-service/user/refreshtoken", body={"refreshToken": rt})
        except HttpError as e:
            log.warning("token refresh failed: %s", e)
            return False
        if not d.get("accessToken"):
            return False
        self.auth.update(token=d["accessToken"], refreshToken=d.get("refreshToken") or rt)
        save("auth.json", self.auth)
        log.info("Bambu token refreshed")
        return True

    def uid(self):
        if not self.auth.get("uid"):
            self.auth["uid"] = self.call("GET", "/v1/design-user-service/my/preference")["uid"]
            save("auth.json", self.auth)
        return self.auth["uid"]

    def devices(self):
        return self.call("GET", "/v1/iot-service/api/user/bind").get("devices") or []

    def tasks(self, limit=20):
        return self.call("GET", f"/v1/user-service/my/tasks?limit={limit}").get("hits") or []

    def spools(self):
        out, offset = [], 0
        for _ in range(20):
            d = self.call("GET", f"{FIL}?offset={offset}&limit=100")
            hits = d.get("hits") or []
            out += hits
            offset += len(hits)
            if not hits or offset >= (d.get("total") or 0):
                break
        return out

    def put_spool(self, record):
        # PUT replaces the whole spool, so the full current record is sent
        # back with only netWeight changed (keeps slot binding, RFID, notes).
        self.call("PUT", FIL, record)


def login_cmd(_):
    email = input("Bambu email: ").strip()
    password = getpass.getpass("Bambu password (hidden): ")
    d = {}
    try:
        d = http("POST", API + "/v1/user-service/user/login", body={"account": email, "password": password})
    except HttpError as e:
        sys.exit(f"Login failed: {e}")
    if not d.get("accessToken") and d.get("loginType") == "verifyCode":
        http("POST", API + "/v1/user-service/user/sendemail/code", body={"email": email, "type": "codeLogin"})
        code = input("Bambu emailed you a code. Enter it: ").strip()
        d = http("POST", API + "/v1/user-service/user/login", body={"account": email, "code": code})
    if not d.get("accessToken"):
        sys.exit(f"Login failed: {d}")
    save("auth.json", {"token": d["accessToken"], "refreshToken": d.get("refreshToken", ""),
                       "savedAt": int(time.time())})
    print("Signed in. Token saved in", _path("auth.json"))


def telegram_cmd(_):
    print("1) In Telegram open @BotFather, send /newbot and follow the steps.")
    print("2) Paste the bot token it gives you here (input is hidden).")
    tok = getpass.getpass("Bot token: ").strip()
    print("3) Now open your new bot in Telegram and send it any message, e.g. /start.")
    input("   Press Enter here after you've sent it… ")
    d = http("GET", f"https://api.telegram.org/bot{tok}/getUpdates")
    chats = [u["message"]["chat"]["id"] for u in d.get("result", []) if "message" in u]
    if not chats:
        sys.exit("No message found. Send the bot a message and run this again.")
    save("telegram.json", {"token": tok, "chat_id": chats[-1]})
    notify("Bambu spool sync is connected to this chat.")
    print("Done. You should have a message from the bot in Telegram.")


# ------------------------------------------------------------- deduction --

def hex6(c):
    return str(c or "").lstrip("#").upper()[:6]


def slot_of(mapping):
    """Global tray index from a print's amsDetailMapping entry -> (ams unit, slot).
    'ams' is the tray index (0-3 on the first AMS); 254/255 = external spool."""
    idx = mapping.get("ams")
    if idx is None or int(idx) >= 254:
        return None
    return int(idx) // 4, int(idx) % 4


def find_spool(spools, dev_id, unit, slot):
    for s in spools:
        if str(s.get("devId") or "") != str(dev_id) or str(s.get("slotId")) != str(slot):
            continue
        if s.get("amsId") not in (None, unit):
            continue
        return s
    return None


def plan_task(task, spools, fraction=1.0):
    """Work out deductions for one print. Returns (changes, problems).
    changes: list of dicts {spool, grams} (grams may be fractional)."""
    changes, problems = [], []
    dev = task.get("deviceId")
    for m in task.get("amsDetailMapping") or []:
        grams = float(m.get("weight") or 0) * fraction
        if grams <= 0:
            continue
        where = slot_of(m)
        if where is None:
            problems.append(f"{grams:.1f} g from the external spool holder (not tracked)")
            continue
        unit, slot = where
        s = find_spool(spools, dev, unit, slot)
        if not s:
            problems.append(f"slot {slot + 1}: no library spool bound to it, {grams:.1f} g not deducted")
            continue
        want_c, have_c = hex6(m.get("targetColor") or m.get("sourceColor")), hex6(s.get("color"))
        want_t = (m.get("targetFilamentType") or m.get("filamentType") or "").upper()
        have_t = (s.get("filamentType") or "").upper()
        if want_c and have_c and want_c != have_c:
            problems.append(f"slot {slot + 1}: print used colour #{want_c} but the bound spool is #{have_c}; "
                            f"{grams:.1f} g not deducted")
            continue
        if want_t and have_t and want_t != have_t:
            problems.append(f"slot {slot + 1}: print used {want_t} but the bound spool is {have_t}; "
                            f"{grams:.1f} g not deducted")
            continue
        changes.append({"spool": s, "slot": slot, "grams": grams})
    return changes, problems


def spool_label(s):
    return f"{s.get('filamentVendor') or ''} {s.get('filamentName') or s.get('filamentType')} #{hex6(s.get('color'))}".strip()


def apply_changes(bambu, state, task, changes, dry_run):
    carry = state.setdefault("carry", {})
    lines = []
    for c in changes:
        s, sid = c["spool"], str(c["spool"]["id"])
        total = carry.get(sid, 0.0) + c["grams"]
        whole = math.floor(total)
        carry[sid] = round(total - whole, 3)
        old = int(s.get("netWeight") or 0)
        new = max(0, old - whole)
        lines.append(f"slot {c['slot'] + 1} {spool_label(s)}: -{c['grams']:.1f} g -> {new} g")
        if not dry_run and new != old:
            bambu.put_spool(dict(s, netWeight=new))
            s["netWeight"] = new
    return lines


# -------------------------------------------------------------- processor --

class Processor:
    def __init__(self, bambu, dry_run):
        self.bambu, self.dry_run = bambu, dry_run
        self.state = load("state.json", {})
        self.lock = threading.Lock()
        self.stop_progress = self.state.setdefault("stop_progress", {})  # task id -> % printed when stopped

    def baseline(self):
        """First start: everything already in the history counts as handled,
        so old prints are never deducted again."""
        if "done" in self.state:
            return
        self.state["done"] = [str(t["id"]) for t in self.bambu.tasks(50)]
        save("state.json", self.state)
        log.info("first start: %d past prints marked as handled", len(self.state["done"]))

    def catch_up(self):
        with self.lock:
            done = set(self.state.get("done", []))
            pending = [t for t in reversed(self.bambu.tasks(30)) if str(t["id"]) not in done]
            final = [t for t in pending if t.get("endTime") and t.get("status") not in (None, 0, 1, 4)]
            if not final:
                return 0
            spools = self.bambu.spools()
            for t in final:
                self._process(t, spools)
            return len(final)

    def _process(self, task, spools):
        tid = str(task["id"])
        stopped = task.get("status") != TASK_OK
        fraction = 1.0
        if stopped:
            pct = self.stop_progress.get(tid)
            if pct is None:
                notify(f"Print \"{task.get('title')}\" was stopped and its progress is unknown, so nothing was "
                       f"deducted. Correct the spools by hand if needed.")
                self._mark(tid)
                return
            fraction = max(0.0, min(1.0, pct / 100))
        changes, problems = plan_task(task, spools, fraction)
        try:
            lines = apply_changes(self.bambu, self.state, task, changes, self.dry_run)
        except HttpError as e:
            notify(f"Could not update spools for \"{task.get('title')}\": {e}. Will retry.")
            return
        head = f"{'[test mode, nothing written] ' if self.dry_run else ''}\"{task.get('title')}\""
        if stopped:
            head += f" (stopped at {fraction * 100:.0f}%)"
        msg = "\n".join([head] + lines + [f"! {p}" for p in problems])
        if lines or problems:
            notify(msg)
        self._mark(tid)

    def _mark(self, tid):
        done = self.state.setdefault("done", [])
        done.append(tid)
        del done[:-300]
        self.stop_progress.pop(tid, None)
        save("state.json", self.state)


# ------------------------------------------------------------------- mqtt --

def run_mqtt(bambu, proc):
    import paho.mqtt.client as mqtt

    devices = {d["dev_id"]: d for d in bambu.devices()}
    if not devices:
        sys.exit("No printers on this Bambu account.")
    live = {sn: {"state": None, "pct": 0, "task": None} for sn in devices}

    def after_print(delay):
        def job():
            deadline = time.time() + RETRY_FOR_S
            time.sleep(delay)
            while time.time() < deadline:
                try:
                    if proc.catch_up():
                        return
                except Exception as e:  # noqa: BLE001
                    log.warning("catch-up after print failed: %s", e)
                time.sleep(60)
        threading.Thread(target=job, daemon=True).start()

    def on_connect(c, u, flags, rc, props=None):
        log.info("MQTT connected (rc=%s)", rc)
        for sn in devices:
            c.subscribe(f"device/{sn}/report")
        after_print(0)  # anything missed while disconnected

    def on_message(c, u, msg):
        sn = msg.topic.split("/")[1]
        try:
            p = json.loads(msg.payload).get("print") or {}
        except ValueError:
            return
        info = live.get(sn)
        if info is None:
            return
        if "mc_percent" in p:
            info["pct"] = p["mc_percent"]
        if p.get("task_id"):
            info["task"] = str(p["task_id"])
        new = p.get("gcode_state")
        if not new or new == info["state"]:
            return
        old, info["state"] = info["state"], new
        log.info("%s: %s -> %s", devices[sn].get("name"), old, new)
        if old in ("RUNNING", "PAUSE", "PREPARE") and new in ("FINISH", "FAILED", "IDLE"):
            if new != "FINISH" and info["task"]:
                proc.stop_progress[info["task"]] = info["pct"]
                save("state.json", proc.state)
            after_print(FINAL_WAIT_S)

    def on_disconnect(c, u, *a):
        log.warning("MQTT disconnected; will reconnect")

    try:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"spool-sync-{bambu.uid()}")
    except AttributeError:  # paho-mqtt 1.x
        client = mqtt.Client(client_id=f"spool-sync-{bambu.uid()}")
    client.tls_set(cert_reqs=ssl.CERT_REQUIRED)
    client.on_connect, client.on_message, client.on_disconnect = on_connect, on_message, on_disconnect
    client.reconnect_delay_set(min_delay=5, max_delay=300)

    def periodic():
        while True:
            time.sleep(CATCHUP_EVERY_S)
            try:
                proc.catch_up()
            except HttpError as e:
                if e.status == 401:
                    notify("Bambu sign-in expired. Run  python3 spool_sync.py login  on the server.")
                log.warning("periodic catch-up failed: %s", e)
            except Exception as e:  # noqa: BLE001
                log.warning("periodic catch-up failed: %s", e)
            # the MQTT password is the token: pick up a refreshed one
            client.username_pw_set(f"u_{bambu.uid()}", bambu.token)
    threading.Thread(target=periodic, daemon=True).start()

    client.username_pw_set(f"u_{bambu.uid()}", bambu.token)
    client.connect(MQTT_HOST, 8883, keepalive=60)
    client.loop_forever(retry_first_connection=True)


# --------------------------------------------------------------- commands --

def run_cmd(a):
    bambu = Bambu()
    proc = Processor(bambu, a.dry_run)
    proc.baseline()
    notify(f"Bambu spool sync started{' in test mode (nothing is written)' if a.dry_run else ''}.")
    run_mqtt(bambu, proc)


def simulate_cmd(a):
    bambu = Bambu()
    spools = bambu.spools()
    tasks = bambu.tasks(a.n)
    print(f"{len(spools)} spools in the library, last {len(tasks)} prints (newest first). Nothing is written.\n")
    print("Bound to slots now:")
    for s in sorted((s for s in spools if s.get("devId")), key=lambda s: str(s.get("slotId"))):
        print(f"  slot {int(s['slotId']) + 1}: {spool_label(s)} | {s.get('netWeight')} g")
    print("\nNote: binding is checked against the CURRENT slots, so prints made with other spools "
          "loaded will show colour mismatches. That is the safety check working.\n")
    for t in tasks:
        changes, problems = plan_task(t, spools)
        print(f"\"{t.get('title')}\" | status {t.get('status')} | {t.get('weight')} g | {t.get('endTime')}")
        for c in changes:
            print(f"   would deduct {c['grams']:.2f} g from slot {c['slot'] + 1} {spool_label(c['spool'])}")
        for p in problems:
            print(f"   ! {p}")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Sync Bambu Filament Library weights from print history.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login").set_defaults(fn=login_cmd)
    sub.add_parser("telegram").set_defaults(fn=telegram_cmd)
    p = sub.add_parser("simulate")
    p.add_argument("n", nargs="?", type=int, default=10)
    p.set_defaults(fn=simulate_cmd)
    p = sub.add_parser("run")
    p.add_argument("--dry-run", action="store_true", help="report only, never write to the library")
    p.set_defaults(fn=run_cmd)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
