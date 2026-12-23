#!/usr/bin/env python3
"""Prometheus exporter for Victron solar chargers read through a MikroTik router.

The charger sends one text frame a second on its VE.Direct port. A VE.Direct to
USB cable plugs into the router's USB port and RouterOS serves that serial port
over TCP (/port remote-access, protocol=tcp-server). This program keeps one
connection per charger, remembers the last valid frame and serves it as
Prometheus text on /metrics.

What the text frame lacks (30 days of daily history, all-time extremes, last
errors, temperature, charge settings) is asked for with the HEX protocol. The
only command ever written to the serial port is Get (7). Set, Restart and
"clear history" exist in that protocol and must never be sent from here.

Usage: vedirect_exporter.py config.json      (see config.example.json)
"""
import datetime
import http.server
import json
import re
import socket
import struct
import sys
import threading
import time

READ_TIMEOUT = 15      # frames come every second; silence = reconnect
RETRY = 10
STALE = 60             # older values are not exported, only victron_up 0
MAX_BUFFER = 65536
START = b"\r\nPID\t"
END = b"\r\nChecksum\t"

HEX_START = 5          # s after a connect: the burst of old bytes must be over
HEX_TIMEOUT = 3        # s for one answer
HEX_TRIES = 2
FAST_EVERY = 60
FULL_EVERY = 3600
FAST_STALE = 300
FULL_STALE = 3 * 3600
DARK = 20.0            # V, a day whose panel maximum is lower has not seen light yet ("dark_volts")

# product id -> name, from the VE.Direct protocol document 3.34
MODELS = {
    0x0300: "BlueSolar MPPT 70/15",
    0xA040: "BlueSolar MPPT 75/50",
    0xA041: "BlueSolar MPPT 150/35",
    0xA042: "BlueSolar MPPT 75/15",
    0xA043: "BlueSolar MPPT 100/15",
    0xA044: "BlueSolar MPPT 100/30",
    0xA045: "BlueSolar MPPT 100/50",
    0xA046: "BlueSolar MPPT 150/70",
    0xA047: "BlueSolar MPPT 150/100",
    0xA049: "BlueSolar MPPT 100/50 rev2",
    0xA04A: "BlueSolar MPPT 100/30 rev2",
    0xA04B: "BlueSolar MPPT 150/35 rev2",
    0xA04C: "BlueSolar MPPT 75/10",
    0xA04D: "BlueSolar MPPT 150/45",
    0xA04E: "BlueSolar MPPT 150/60",
    0xA04F: "BlueSolar MPPT 150/85",
    0xA050: "SmartSolar MPPT 250/100",
    0xA051: "SmartSolar MPPT 150/100",
    0xA052: "SmartSolar MPPT 150/85",
    0xA053: "SmartSolar MPPT 75/15",
    0xA054: "SmartSolar MPPT 75/10",
    0xA055: "SmartSolar MPPT 100/15",
    0xA056: "SmartSolar MPPT 100/30",
    0xA057: "SmartSolar MPPT 100/50",
    0xA058: "SmartSolar MPPT 150/35",
    0xA059: "SmartSolar MPPT 150/100 rev2",
    0xA05A: "SmartSolar MPPT 150/85 rev2",
    0xA05B: "SmartSolar MPPT 250/70",
    0xA05C: "SmartSolar MPPT 250/85",
    0xA05D: "SmartSolar MPPT 250/60",
    0xA05E: "SmartSolar MPPT 250/45",
    0xA05F: "SmartSolar MPPT 100/20",
    0xA060: "SmartSolar MPPT 100/20 48V",
    0xA061: "SmartSolar MPPT 150/45",
    0xA062: "SmartSolar MPPT 150/60",
    0xA063: "SmartSolar MPPT 150/70",
    0xA064: "SmartSolar MPPT 250/85 rev2",
    0xA065: "SmartSolar MPPT 250/100 rev2",
    0xA066: "BlueSolar MPPT 100/20",
    0xA067: "BlueSolar MPPT 100/20 48V",
    0xA068: "SmartSolar MPPT 250/60 rev2",
    0xA069: "SmartSolar MPPT 250/70 rev2",
    0xA06A: "SmartSolar MPPT 150/45 rev2",
    0xA06B: "SmartSolar MPPT 150/60 rev2",
    0xA06C: "SmartSolar MPPT 150/70 rev2",
    0xA06D: "SmartSolar MPPT 150/85 rev3",
    0xA06E: "SmartSolar MPPT 150/100 rev3",
    0xA06F: "BlueSolar MPPT 150/45 rev2",
    0xA070: "BlueSolar MPPT 150/60 rev2",
    0xA071: "BlueSolar MPPT 150/70 rev2",
    0xA072: "BlueSolar MPPT 150/45 rev3",
    0xA073: "SmartSolar MPPT 150/45 rev3",
    0xA074: "SmartSolar MPPT 75/10 rev2",
    0xA075: "SmartSolar MPPT 75/15 rev2",
    0xA076: "BlueSolar MPPT 100/30 rev3",
    0xA077: "BlueSolar MPPT 100/50 rev3",
    0xA078: "BlueSolar MPPT 150/35 rev3",
    0xA079: "BlueSolar MPPT 75/10 rev2",
    0xA07A: "BlueSolar MPPT 75/15 rev2",
    0xA07B: "BlueSolar MPPT 100/15 rev2",
    0xA07C: "BlueSolar MPPT 75/10 rev3",
    0xA07D: "BlueSolar MPPT 75/15 rev3",
    0xA07E: "SmartSolar MPPT 100/30 12V",
    0xA07F: "All-In-1 SmartSolar MPPT 75/15 12V",
    0xA080: "SmartSolar MPPT 250/60 rev3",
    0xA081: "SmartSolar MPPT 250/70 rev3",
    0xA102: "SmartSolar MPPT VE.Can 150/70",
    0xA103: "SmartSolar MPPT VE.Can 150/45",
    0xA104: "SmartSolar MPPT VE.Can 150/60",
    0xA105: "SmartSolar MPPT VE.Can 150/85",
    0xA106: "SmartSolar MPPT VE.Can 150/100",
    0xA107: "SmartSolar MPPT VE.Can 250/45",
    0xA108: "SmartSolar MPPT VE.Can 250/60",
    0xA109: "SmartSolar MPPT VE.Can 250/70",
    0xA10A: "SmartSolar MPPT VE.Can 250/85",
    0xA10B: "SmartSolar MPPT VE.Can 250/100",
    0xA10C: "SmartSolar MPPT VE.Can 150/70 rev2",
    0xA10D: "SmartSolar MPPT VE.Can 150/85 rev2",
    0xA10E: "SmartSolar MPPT VE.Can 150/100 rev2",
    0xA10F: "BlueSolar MPPT VE.Can 150/100",
    0xA112: "BlueSolar MPPT VE.Can 250/70",
    0xA113: "BlueSolar MPPT VE.Can 250/100",
    0xA114: "SmartSolar MPPT VE.Can 250/70 rev2",
    0xA115: "SmartSolar MPPT VE.Can 250/100 rev2",
    0xA116: "SmartSolar MPPT VE.Can 250/85 rev2",
    0xA117: "BlueSolar MPPT VE.Can 150/100 rev2",
}

# VE.Direct field -> (metric, factor, help)
FIELDS = {
    "V": ("victron_battery_voltage_volts", 0.001, "Battery voltage"),
    "I": ("victron_battery_current_amperes", 0.001, "Battery current (charging is positive)"),
    "VPV": ("victron_panel_voltage_volts", 0.001, "Panel voltage"),
    "PPV": ("victron_panel_power_watts", 1, "Panel power"),
    "IL": ("victron_load_current_amperes", 0.001, "Load output current"),
    "CS": ("victron_charge_state", 1, "State of operation (0 off, 2 fault, 3 bulk, 4 absorption, 5 float)"),
    "MPPT": ("victron_mppt_mode", 1, "Tracker mode (0 off, 1 voltage/current limited, 2 MPP tracking)"),
    "ERR": ("victron_error_code", 1, "Error code (0 = none)"),
    "OR": ("victron_off_reason", 1, "Off reason bitmask (1 = no input power)"),
    "LOAD": ("victron_load_on", 1, "Load output on"),
    "H19": ("victron_yield_total_kwh", 0.01, "Yield total (user resettable)"),
    "H20": ("victron_yield_today_kwh", 0.01, "Yield today"),
    "H21": ("victron_power_max_today_watts", 1, "Maximum power today"),
    "H22": ("victron_yield_yesterday_kwh", 0.01, "Yield yesterday"),
    "H23": ("victron_power_max_yesterday_watts", 1, "Maximum power yesterday"),
}

TOTAL = 0x104F
DAY0, DAYS = 0x1050, 31    # 0x1050 = the running day ... 0x106E = 30 days back
# register -> (metric, struct format, factor, value meaning "not available", help)
FAST = {
    0xEDDB: ("victron_charger_temperature_celsius", "<h", 0.01, 0x7FFF, "Internal temperature of the charger"),
    0xEDBD: ("victron_panel_current_amperes", "<H", 0.1, 0xFFFF, "Panel current"),
}
SETTINGS = {
    0xEDF7: ("victron_setting_absorption_volts", "<H", 0.01, 0xFFFF, "Setting: absorption voltage"),
    0xEDF6: ("victron_setting_float_volts", "<H", 0.01, 0xFFFF, "Setting: float voltage"),
    0xEDF4: ("victron_setting_equalisation_volts", "<H", 0.01, 0xFFFF, "Setting: equalisation voltage"),
    0xEDF0: ("victron_setting_charge_current_max_amperes", "<H", 0.1, 0xFFFF, "Setting: maximum charge current"),
}
FAST_REGS = [DAY0] + list(FAST)
FULL_REGS = [TOTAL] + [DAY0 + i for i in range(DAYS)] + list(SETTINGS) + list(FAST)

# key of parse_day() -> (metric, help); every one carries day="<calendar days ago>"
DAY_FIELDS = {
    "yield": ("victron_day_yield_kwh", "Yield of the day"),
    "consumed": ("victron_day_consumed_kwh", "Consumption of the load output on the day"),
    "vbat_max": ("victron_day_battery_voltage_max_volts", "Highest battery voltage of the day"),
    "vbat_min": ("victron_day_battery_voltage_min_volts", "Lowest battery voltage of the day"),
    "power_max": ("victron_day_power_max_watts", "Maximum panel power of the day"),
    "ibat_max": ("victron_day_battery_current_max_amperes", "Maximum battery current of the day"),
    "vpv_max": ("victron_day_panel_voltage_max_volts", "Highest panel voltage of the day"),
    "error": ("victron_day_error_code", "Most recent error of the day (0 = none)"),
}
TOTAL_FIELDS = {
    "vpv_max": ("victron_total_panel_voltage_max_volts", "Highest panel voltage ever recorded"),
    "vbat_max": ("victron_total_battery_voltage_max_volts", "Highest battery voltage ever recorded"),
    "vbat_min": ("victron_total_battery_voltage_min_volts", "Lowest battery voltage ever recorded"),
}


def hex_get(reg):
    body = struct.pack("<HB", reg, 0)
    return b":7%s%02X\n" % (body.hex().upper().encode(), (0x55 - 7 - sum(body)) % 256)


def hex_answers(buf):
    """([(register, flags, value)] of valid Get answers, rest of the buffer)."""
    out, pos = [], 0
    for m in re.finditer(rb":([0-9A-F])((?:[0-9A-F]{2})+)\n", buf):
        pos = m.end()
        body = bytes.fromhex(m.group(2).decode())
        if m.group(1) == b"7" and len(body) >= 4 and (7 + sum(body)) % 256 == 0x55:
            out.append((struct.unpack("<H", body[:2])[0], body[2], body[3:-1]))
    return out, buf[pos:][-512:]


def parse_day(v):
    y, used, bmax, bmin = struct.unpack("<IIHH", v[1:13])
    bulk, absorption, floating, power, ibat, vpv, seq = struct.unpack("<HHHIHHH", v[18:34])
    day = {"yield": y / 100, "vbat_max": bmax / 100, "vbat_min": bmin / 100, "error": v[14],
           "power_max": power, "ibat_max": ibat / 10, "vpv_max": vpv / 100, "seq": seq,
           "minutes": {"bulk": bulk, "absorption": absorption, "float": floating}}
    if used != 0xFFFFFFFF:      # models without a load output do not measure it
        day["consumed"] = used / 100
    return day


def parse_total(v):
    vpv, vmax = struct.unpack("<HH", v[14:18])
    total = {"errors": list(v[2:6]), "vpv_max": vpv / 100, "vbat_max": vmax / 100}
    if len(v) >= 21:            # since firmware 1.17
        total["vbat_min"] = struct.unpack("<H", v[19:21])[0] / 100
    return total


def day_date(day, now, dark=DARK):
    """Date of the running day record. The charger starts a new day after dark,
    not at midnight: in the evening the running record belongs to tomorrow."""
    today = datetime.date.fromtimestamp(now)
    evening = datetime.datetime.fromtimestamp(now).hour >= 12
    return today + datetime.timedelta(days=int(evening and day["vpv_max"] < dark))


class Registers:
    """Asks for one register at a time and keeps the answers of one device."""

    def __init__(self, dark=DARK):
        self.dark = dark
        self.lock = threading.Lock()
        self.values = {}        # register -> (time, value) of FAST and SETTINGS
        self.total = (0.0, None)
        self.days = {}          # date -> (time, day)
        self.first = None       # (date, sequence number) of the running day
        self.failed = 0
        self.connected(0.0)

    def connected(self, mono):
        self.queue, self.pending, self.buf = [], None, b""
        self.next_fast = self.next_full = mono + HEX_START
        self.day_number = None

    def poll(self, send, mono, day_number):
        """Called about once a second; day_number = HSDS of the text frame."""
        if day_number != self.day_number:
            if self.day_number is not None:     # the charger has just started a new day
                self.next_full = mono
            self.day_number = day_number
        if self.pending:
            reg, sent, tries = self.pending
            if mono - sent < HEX_TIMEOUT:
                return
            if tries >= HEX_TRIES:
                with self.lock:
                    self.failed += 1
                self.pending = None
            else:
                send(hex_get(reg))
                self.pending = (reg, mono, tries + 1)
                return
        if not self.queue:
            if mono >= self.next_full:
                self.queue = list(FULL_REGS)
                self.next_full, self.next_fast = mono + FULL_EVERY, mono + FAST_EVERY
            elif mono >= self.next_fast:
                self.queue, self.next_fast = list(FAST_REGS), mono + FAST_EVERY
        if self.queue:
            reg = self.queue.pop(0)
            send(hex_get(reg))
            self.pending = (reg, mono, 1)

    def feed(self, data, now):
        """Takes the awaited answer. Anything not asked for is ignored:
        RouterOS may replay old answers and the charger sends its own updates."""
        answers, self.buf = hex_answers(self.buf + data)
        for reg, flags, value in answers:
            if self.pending and reg == self.pending[0]:
                self.pending = None
                if flags == 0:              # otherwise unknown register or an empty day
                    try:
                        self.store(reg, value, now)
                    except struct.error:
                        with self.lock:
                            self.failed += 1

    def store(self, reg, value, now):
        with self.lock:
            if reg == TOTAL:
                self.total = (now, parse_total(value))
            elif DAY0 <= reg < DAY0 + DAYS:
                day = parse_day(value)
                if reg == DAY0:
                    self.first = (day_date(day, now, self.dark), day["seq"])
                    date = self.first[0]
                elif self.first is None:
                    return
                else:
                    # by the sequence number (0..364), so that a day started in the
                    # middle of a refresh does not shift the dates
                    back = (self.first[1] - day["seq"]) % 365
                    if back >= DAYS:
                        return
                    date = self.first[0] - datetime.timedelta(days=back)
                self.days[date] = (now, day)
                for old in [d for d, (seen, _) in self.days.items() if now - seen > FULL_STALE]:
                    del self.days[old]
            else:
                _, fmt, factor, missing, _ = {**FAST, **SETTINGS}[reg]
                raw, = struct.unpack(fmt, value)
                if raw == missing:
                    self.values.pop(reg, None)
                else:
                    self.values[reg] = (now, raw * factor)

    def rows(self, now):
        """[(metric, help, extra labels, value)] of everything fresh."""
        out = []
        with self.lock:
            for regs, stale in ((FAST, FAST_STALE), (SETTINGS, FULL_STALE)):
                for reg, (name, _, _, _, text) in regs.items():
                    seen, value = self.values.get(reg, (0.0, None))
                    if value is not None and now - seen <= stale:
                        out.append((name, text, {}, value))
            seen, total = self.total
            if total and now - seen <= FULL_STALE:
                out += [(name, text, {}, total[k]) for k, (name, text) in TOTAL_FIELDS.items() if k in total]
                out += [("victron_total_error_code", "Last four errors (position 1 = most recent, 0 = none)",
                         {"position": i}, code) for i, code in enumerate(total["errors"], 1)]
            today = datetime.date.fromtimestamp(now)
            for date, (seen, day) in sorted(self.days.items(), reverse=True):
                ago = (today - date).days
                if ago < 0 or now - seen > FULL_STALE:
                    continue
                lab = {"day": ago}
                midnight = datetime.datetime.combine(date, datetime.time()).timestamp()
                out.append(("victron_day_date_seconds", "Local midnight of the day", lab, midnight))
                out += [(name, text, lab, day[k]) for k, (name, text) in DAY_FIELDS.items() if k in day]
                out += [("victron_day_charge_minutes", "Minutes of the day in the charge stage",
                         dict(lab, stage=stage), value) for stage, value in day["minutes"].items()]
        return out


def extract(buf):
    """(valid frames, bad checksum count, rest of the buffer). A frame starts at
    the last PID before its Checksum: right after a connect RouterOS sends the
    tail of an old frame many times over, which must not swallow a good one."""
    frames, bad = [], 0
    while True:
        end = buf.find(END)
        if end < 0 or len(buf) <= end + len(END):
            return frames, bad, buf[-MAX_BUFFER:]
        stop = end + len(END) + 1
        start = buf.rfind(START, 0, end)
        if start >= 0:
            raw = buf[start:stop]
            if sum(raw) % 256 == 0:
                frames.append(parse(raw[:raw.rfind(END)]))
            else:
                bad += 1
        buf = buf[stop:]


def parse(raw):
    out = {}
    for line in raw.decode("latin-1").split("\r\n"):
        key, sep, value = line.partition("\t")
        if sep:
            out[key] = value
    return out


def number(value):
    if value in ("ON", "OFF"):
        return int(value == "ON")
    return int(value, 0)


class Device:
    def __init__(self, conf):
        self.conf = conf
        self.labels = {"instance": conf.get("instance", conf["host"]), "name": conf.get("name", conf["host"])}
        self.lock = threading.Lock()
        self.frame, self.seen = {}, 0.0
        self.good = self.bad = self.connects = 0
        self.last_error = None
        self.registers = Registers(conf.get("dark_volts", DARK))

    def note(self, text):
        # one line per change, not one per retry
        if text != self.last_error:
            print("%s: %s" % (self.labels["name"], text or "receiving frames"), flush=True)
            self.last_error = text

    def read(self):
        addr = (self.conf["host"], self.conf["port"])
        with socket.create_connection(addr, READ_TIMEOUT) as s:
            with self.lock:
                self.connects += 1
            buf, last = b"", time.monotonic()
            regs = self.registers
            regs.connected(last)
            s.settimeout(1)
            while True:
                try:
                    data = s.recv(65536)
                    if not data:
                        raise OSError("connection closed by the router")
                except socket.timeout:
                    data = b""
                regs.feed(data, time.time())
                frames, bad, buf = extract(buf + data)
                if frames or bad:
                    with self.lock:
                        self.bad += bad
                        if frames:
                            self.good += len(frames)
                            self.frame, self.seen = frames[-1], time.time()
                if frames:
                    last = time.monotonic()
                    self.note("")
                elif time.monotonic() - last > READ_TIMEOUT:
                    raise OSError("no valid frame for %d s" % READ_TIMEOUT)
                if self.frame:
                    regs.poll(s.sendall, time.monotonic(), self.frame.get("HSDS"))

    def run(self):
        while True:
            try:
                self.read()
            except OSError as exc:
                self.note(str(exc) or type(exc).__name__)
            time.sleep(RETRY)

    def snapshot(self):
        with self.lock:
            return dict(self.frame), self.seen, self.good, self.bad, self.connects


def esc(value):
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def render(devices, now=None):
    now = time.time() if now is None else now
    rows = {}

    def add(name, kind, text, labels, value):
        rows.setdefault(name, (kind, text, []))[2].append(
            "%s{%s} %s" % (name, ",".join('%s="%s"' % (k, esc(v)) for k, v in labels.items()), value))

    for d in devices:
        frame, seen, good, bad, connects = d.snapshot()
        lab = d.labels
        fresh = bool(frame) and now - seen <= STALE
        add("victron_up", "gauge", "1 = a valid frame in the last %d s" % STALE, lab, int(fresh))
        add("victron_frames_total", "counter", "Valid frames read", lab, good)
        add("victron_bad_frames_total", "counter", "Frames with a wrong checksum", lab, bad)
        add("victron_connects_total", "counter", "TCP connections to the serial port", lab, connects)
        add("victron_register_errors_total", "counter", "Registers without a usable answer", lab, d.registers.failed)
        if not fresh:
            continue
        pid = frame.get("PID", "")
        try:
            model = MODELS.get(int(pid, 0), pid)
        except ValueError:
            model = pid
        add("victron_info", "gauge", "Device identification",
            dict(lab, model=model, firmware=frame.get("FW", ""), serial=frame.get("SER#", "")), 1)
        for key, (name, factor, text) in FIELDS.items():
            try:
                value = number(frame[key])
            except (KeyError, ValueError):
                continue
            add(name, "gauge", text, lab, "%.10g" % (value * factor))
        for name, text, extra, value in d.registers.rows(now):
            add(name, "gauge", text, dict(lab, **extra), "%.10g" % value)
    out = []
    for name, (kind, text, lines) in rows.items():
        out += ["# HELP %s %s" % (name, text), "# TYPE %s %s" % (name, kind)] + lines
    return "\n".join(out) + "\n"


def main():
    if len(sys.argv) != 2:
        sys.exit("usage: %s config.json" % sys.argv[0])
    with open(sys.argv[1]) as fh:
        conf = json.load(fh)
    devices = [Device(c) for c in conf["devices"]]
    for d in devices:
        threading.Thread(target=d.run, daemon=True).start()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/metrics":
                self.send_error(404)
                return
            body = render(devices).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    http.server.ThreadingHTTPServer((conf.get("listen", "127.0.0.1"), conf.get("port", 9437)), Handler).serve_forever()


if __name__ == "__main__":
    main()
