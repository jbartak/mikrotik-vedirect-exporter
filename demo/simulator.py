#!/usr/bin/env python3
"""A fake solar charger behind a fake RouterOS serial port, for the demo and the tests.

simulator.py serve [port]            text frames + answers to HEX Get over TCP
simulator.py history HOURS FILE      the same charger's past as OpenMetrics text,
                                     for "promtool tsdb create-blocks-from openmetrics"

Everything is made up. The state depends only on the clock (one step a minute,
weather seeded by the date), so the history and the live data fit together.
"""
import datetime
import math
import pathlib
import random
import socket
import struct
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import vedirect_exporter as ve  # noqa: E402

DAYS_BACK = 33
PANELS = 640            # W
LOAD = 70               # W, always on
CAPACITY = 200          # Ah, 24 V lead-acid battery
ABSORPTION, FLOAT, EQUALISATION, MAX_CURRENT = 28.8, 27.6, 28.8, 40
SUNRISE, SUNSET = 6.5, 18.5


class Charger:
    def __init__(self, start):
        self.minute = int(start // 60)
        self.soc, self.total, self.seq = 0.8, 1234.5, 100
        self.dark, self.absorbed, self.stage = 0, 0, 0
        self.days = []                  # finished days, newest first
        self.day = self.new_day()
        self.step()

    def new_day(self):
        return {"yield": 0.0, "vbat_max": 0.0, "vbat_min": 99.0, "power": 0, "ibat": 0.0,
                "vpv": 0.0, "minutes": [0, 0, 0], "seq": self.seq}

    def advance(self, now):
        while self.minute < int(now // 60):
            self.minute += 1
            self.step()

    def step(self):
        t = datetime.datetime.fromtimestamp(self.minute * 60)
        hour = t.hour + t.minute / 60
        weather = random.Random(t.toordinal())
        clear, phase = weather.choice((0.98, 0.9, 0.8, 0.55, 0.3)), weather.random() * 9
        noise = random.Random(self.minute)
        height = math.sin(math.pi * (hour - SUNRISE) / (SUNSET - SUNRISE)) if SUNRISE < hour < SUNSET else 0
        clouds = clear ** 0.5 - (1 - clear) * (1 + math.sin(hour * 5 + phase) + 0.6 * math.sin(hour * 17 + phase)) / 2
        available = PANELS * height ** 1.3 * min(1, max(0.08, clouds * (0.97 + 0.05 * noise.random())))
        if available < 6:
            available = 0

        ocv = 22.6 + 2.7 * self.soc
        resistance = 0.02 + 0.2 * self.soc ** 6 if available else 0.03
        load = LOAD / 25.5
        amps = min(available / 27.5, MAX_CURRENT)
        volts = ocv + (amps - load) * resistance
        if not available:
            self.stage = 0
        elif self.stage in (0, 3):
            self.stage = 4 if volts >= ABSORPTION else 3
            self.absorbed = 0
        if self.stage == 4:
            self.absorbed += 1
            if self.absorbed > 120:
                self.stage = 5
        if self.stage in (4, 5):
            target = ABSORPTION if self.stage == 4 else FLOAT
            decay = math.exp(-self.absorbed / 50) if self.stage == 4 else 0.02
            wanted = load + max(0.4, (target - ocv) / resistance * decay)
            if wanted <= amps:
                amps, volts = wanted, target
            else:
                volts = min(volts, target)
        self.volts = volts + 0.02 * (noise.random() - 0.5)
        self.amps = amps
        self.watts = int(amps * self.volts / 0.97)
        self.vpv = 66 + 5 * noise.random() - 4 * height if available else 0.3 + 40 * max(0, height) ** 0.5
        self.mode = 0 if not available else 2 if self.stage == 3 else 1
        self.temperature = 14 + 6 * height + amps * 0.7
        self.soc = min(1.0, max(0.2, self.soc + (amps * 0.93 - load) / 60 / CAPACITY))

        d = self.day
        kwh = self.watts / 60000
        self.total += kwh
        d["yield"] += kwh
        d["vbat_max"], d["vbat_min"] = max(d["vbat_max"], self.volts), min(d["vbat_min"], self.volts)
        d["power"], d["ibat"] = max(d["power"], self.watts), max(d["ibat"], amps)
        d["vpv"] = max(d["vpv"], self.vpv)
        if self.stage:
            d["minutes"][self.stage - 3] += 1

        # like the real thing: a new day starts half an hour after dark
        self.dark = 0 if height else self.dark + 1
        if self.dark == 30 and hour > 12:
            self.seq = (self.seq + 1) % 365
            self.days = [d] + self.days[:29]
            self.day = self.new_day()
            self.day.update(vbat_max=self.volts, vbat_min=self.volts, vpv=self.vpv)

    def frame(self):
        yesterday = self.days[0] if self.days else self.new_day()
        fields = (("PID", "0xA077"), ("FW", "164"), ("SER#", "HQ0000DEMO0"),
                  ("V", round(self.volts * 100) * 10), ("I", round(self.amps * 10) * 100),
                  ("VPV", round(self.vpv * 100) * 10), ("PPV", self.watts), ("CS", self.stage),
                  ("MPPT", self.mode), ("OR", "0x%08X" % (not self.stage)), ("ERR", 0), ("LOAD", "ON"),
                  ("H19", int(self.total * 100)), ("H20", int(self.day["yield"] * 100)),
                  ("H21", self.day["power"]), ("H22", int(yesterday["yield"] * 100)),
                  ("H23", yesterday["power"]), ("HSDS", self.seq))
        raw = b"".join(b"\r\n%s\t%s" % (k.encode(), str(v).encode()) for k, v in fields) + ve.END
        return raw + bytes([-sum(raw) % 256])

    def register(self, reg):
        """Value of a HEX register, None = unknown."""
        settings = {0xEDF7: ABSORPTION * 100, 0xEDF6: FLOAT * 100, 0xEDF4: EQUALISATION * 100, 0xEDF0: MAX_CURRENT * 10}
        if reg in settings:
            return struct.pack("<H", round(settings[reg]))
        if reg == 0xEDDB:
            return struct.pack("<h", round(self.temperature * 100))
        if reg == 0xEDBD:
            return struct.pack("<H", round(self.watts / max(self.vpv, 1) * 10))
        days = [self.day] + self.days
        if reg == ve.TOTAL:
            return (bytes(14) + struct.pack("<HH", round(max(d["vpv"] for d in days) * 100), 2910)
                    + b"\0" + struct.pack("<H", round(min(d["vbat_min"] for d in days) * 100)) + bytes(13))
        if ve.DAY0 <= reg < ve.DAY0 + len(days):
            d = days[reg - ve.DAY0]
            return (b"\0" + struct.pack("<IIHH", int(d["yield"] * 100), 0xFFFFFFFF, round(d["vbat_max"] * 100),
                                        round(d["vbat_min"] * 100)) + bytes(5)
                    + struct.pack("<HHHIHHH", *d["minutes"], d["power"], round(d["ibat"] * 10),
                                  round(d["vpv"] * 100), d["seq"]))
        return None

    def answer(self, request):
        """Answer to one HEX line. Only Get is understood, as nothing else may be sent."""
        found = ve.re.fullmatch(rb":7([0-9A-F]{4})00[0-9A-F]{2}", request)
        if not found:
            return b""
        reg, = struct.unpack("<H", bytes.fromhex(found[1].decode()))
        value = self.register(reg)
        body = struct.pack("<HB", reg, 0 if value is not None else 1) + (value or b"")
        return b":7%s%02X\n" % (body.hex().upper().encode(), (0x55 - 7 - sum(body)) % 256)


def replayed(until):
    charger = Charger(until - DAYS_BACK * 86400)
    charger.advance(until)
    return charger


def serve_client(client, charger, interval=1.0, clock=time.time, log=None):
    """One connection. RouterOS first repeats the tail of an old frame many times."""
    client.sendall(charger.frame()[-60:] * 500)
    client.settimeout(interval)
    buf = b""
    while True:
        charger.advance(clock())
        client.sendall(charger.frame())
        try:
            data = client.recv(4096)
            if not data:
                return
        except socket.timeout:
            continue
        *lines, buf = (buf + data).split(b"\n")
        for line in lines:
            if log is not None:
                log.append(line)
            client.sendall(charger.answer(line))
        time.sleep(interval)


def serve(port):
    charger = replayed(time.time())
    with socket.create_server(("", port)) as server:
        print("fake charger on tcp/%d" % port, flush=True)
        while True:                     # one client at a time, like RouterOS
            client, _ = server.accept()
            with client:
                try:
                    serve_client(client, charger)
                except OSError:
                    pass


def history(hours, path, conf):
    now = int(time.time() // 60) * 60
    start = now - hours * 3600
    charger, families = replayed(start), {}
    for t in range(start, now, 60):
        charger.advance(t)
        device = ve.Device(conf)
        frames, _, _ = ve.extract(charger.frame())
        device.frame, device.seen, device.good, device.connects = frames[-1], t, (t - start) + 1, 1
        for reg in [ve.TOTAL, ve.DAY0, ve.DAY0 + 1] + list(ve.SETTINGS) + list(ve.FAST):
            device.registers.store(reg, charger.register(reg), t)
        for line in ve.render([device], t).splitlines():
            if not line.startswith("#"):
                series, value = line.rsplit(" ", 1)
                series = series.replace("{", '{job="victron",', 1)
                families.setdefault(line.split("{")[0], []).append("%s %s %d" % (series, value, t))
    with open(path, "w") as out:
        for lines in families.values():
            out.write("\n".join(lines) + "\n")
        out.write("# EOF\n")


if __name__ == "__main__":
    if sys.argv[1:2] == ["serve"]:
        serve(int(sys.argv[2]) if len(sys.argv) > 2 else 9999)
    elif sys.argv[1:2] == ["history"] and len(sys.argv) == 4:
        history(int(sys.argv[2]), sys.argv[3], {"host": "simulator", "instance": "192.0.2.1", "name": "Demo site"})
    else:
        sys.exit(__doc__)
