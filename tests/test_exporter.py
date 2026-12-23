import datetime
import pathlib
import struct
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import vedirect_exporter as ve  # noqa: E402

# a frame of a real BlueSolar MPPT 100/50 rev3 (serial number replaced)
FIELDS = [("PID", "0xA077"), ("FW", "164"), ("SER#", "HQ0000TEST0"), ("V", "24350"), ("I", "-120"),
          ("VPV", "70"), ("PPV", "0"), ("CS", "0"), ("MPPT", "0"), ("OR", "0x00000001"), ("ERR", "0"),
          ("LOAD", "ON"), ("H19", "89027"), ("H20", "0"), ("H21", "0"), ("H22", "12"), ("H23", "49"),
          ("HSDS", "238")]


def frame(**over):
    raw = b"".join(("\r\n%s\t%s" % (k, over.get(k, v))).encode() for k, v in FIELDS) + b"\r\nChecksum\t"
    return raw + bytes([-sum(raw) % 256])


class Extract(unittest.TestCase):
    def test_split_anywhere(self):
        data, n = frame() * 3, 0
        for size in (1, 7, 200):
            buf, got = b"", []
            for i in range(0, len(data), size):
                f, bad, buf = ve.extract(buf + data[i:i + size])
                got += f
                self.assertEqual(bad, 0)
            self.assertEqual(len(got), 3)
            self.assertEqual(got[0]["V"], "24350")

    def test_connect_burst_does_not_swallow_a_frame(self):
        junk = b"PPV\t0\r\nCS\t0" + b"\r\nHSDS\t238\r\nChecksum\tk\nH20\t0\r\nH21\t0" * 5000
        frames, bad, _ = ve.extract(junk + frame())
        self.assertEqual((len(frames), bad), (1, 0))

    def test_bad_checksum_and_truncated_frame(self):
        broken = frame().replace(b"24350", b"24351")
        frames, bad, _ = ve.extract(broken + frame()[:60] + frame())
        self.assertEqual((len(frames), bad), (1, 1))

    def test_buffer_is_bounded(self):
        self.assertLessEqual(len(ve.extract(b"x" * 300000)[2]), ve.MAX_BUFFER)


class Render(unittest.TestCase):
    def setUp(self):
        self.d = ve.Device({"instance": "192.0.2.1", "name": "Demo site", "host": "x", "port": 1})
        self.d.frame, self.d.seen = ve.extract(frame())[0][0], 1000.0

    def test_values(self):
        text = ve.render([self.d], now=1001)
        lab = '{instance="192.0.2.1",name="Demo site"}'
        for line in ("victron_up%s 1", "victron_battery_voltage_volts%s 24.35",
                     "victron_battery_current_amperes%s -0.12", "victron_load_on%s 1",
                     "victron_off_reason%s 1", "victron_yield_total_kwh%s 890.27",
                     "victron_yield_yesterday_kwh%s 0.12"):
            self.assertIn(line % lab + "\n", text)
        self.assertIn('model="BlueSolar MPPT 100/50 rev3",firmware="164",serial="HQ0000TEST0"} 1', text)

    def test_stale_values_are_dropped(self):
        text = ve.render([self.d], now=1000 + ve.STALE + 1)
        self.assertIn('victron_up{instance="192.0.2.1",name="Demo site"} 0', text)
        self.assertNotIn("victron_battery_voltage_volts", text)


def day(seq, vpv=3150, y=12, bulk=469):
    return (b"\0" + struct.pack("<IIHH", y, 0xFFFFFFFF, 2342, 2237) + bytes(5)
            + struct.pack("<HHHIHHH", bulk, 0, 0, 49, 20, vpv, seq))


def answer(reg, value, flags=0):
    body = struct.pack("<HB", reg, flags) + value
    return b":7%s%02X\n" % (body.hex().upper().encode(), (0x55 - 7 - sum(body)) % 256)


def at(d, h, m=0):
    return datetime.datetime(2026, 12, d, h, m).timestamp()


class Hex(unittest.TestCase):
    def setUp(self):
        self.r = ve.Registers()

    def ask(self, reg, value, now, flags=0):
        self.r.pending = (reg, 0, 1)
        self.r.feed(answer(reg, value, flags), now)

    def values(self, name, now):
        return {tuple(l.values()): v for n, _, l, v in self.r.rows(now) if n == name}

    def test_get_command(self):
        # example of the Victron HEX protocol document
        self.assertEqual(ve.hex_get(0xEDF0), b":7F0ED0071\n")

    def test_only_get_is_ever_sent(self):
        sent, mono = [], 0.0
        for _ in range(5000):
            mono += 1
            self.r.poll(sent.append, mono, "238")
        self.assertTrue(sent)
        self.assertTrue(all(s.startswith(b":7") for s in sent))
        self.assertEqual({int.from_bytes(bytes.fromhex(s[2:6].decode()), "little") for s in sent},
                         set(ve.FULL_REGS))

    def test_real_answers(self):
        # answers of a real BlueSolar MPPT 100/50 rev3
        got, _ = ve.hex_answers(
            b":ABBED000D0096\n:74F1000010021000000C35B0100C35B01008727E10B1E8903FFFFFFFFFFFFFFFFFFFFFFFFFF58\n"
            b"Checksum\tk:75010000000000000FFFFFFFF8609000900000000000000000000000000000000004300EE0029\n")
        self.assertEqual([g[0] for g in got], [0x104F, 0x1050])
        self.assertEqual(ve.parse_total(got[0][2]),
                         {"errors": [33, 0, 0, 0], "vpv_max": 101.19, "vbat_max": 30.41, "vbat_min": 9.05})
        d = ve.parse_day(got[1][2])
        self.assertEqual((d["vbat_max"], d["vbat_min"], d["vpv_max"], d["seq"]), (24.38, 23.04, 0.67, 238))
        self.assertNotIn("consumed", d)

    def test_split_and_corrupted_answers(self):
        a = answer(0xEDDB, b"\xe4\x07")
        got, rest = ve.hex_answers(a[:9])
        self.assertEqual(got, [])
        self.assertEqual(ve.hex_answers(rest + a[9:])[0], [(0xEDDB, 0, b"\xe4\x07")])
        self.assertEqual(ve.hex_answers(a.replace(b"E407", b"E507"))[0], [])

    def test_unasked_answer_is_ignored(self):
        self.r.feed(answer(0xEDDB, b"\xe4\x07"), 1000)
        self.assertEqual(self.r.values, {})

    def test_evening_record_belongs_to_tomorrow(self):
        now = at(22, 22)
        self.ask(0x1050, day(238, vpv=67, y=0, bulk=0), now)
        self.ask(0x1051, day(237), now)
        self.assertEqual(self.values("victron_day_yield_kwh", now), {(0,): 0.12})
        # the same answers after midnight, before the next refresh
        self.assertEqual(self.values("victron_day_yield_kwh", at(23, 0, 5)), {(0,): 0, (1,): 0.12})
        self.assertEqual(self.values("victron_day_date_seconds", at(23, 0, 5))[(1,)], at(22, 0))

    def test_daytime_and_morning_record_is_today(self):
        for now, vpv in ((at(22, 14), 3100), (at(22, 5), 67)):
            self.ask(0x1050, day(237, vpv=vpv), now)
            self.assertEqual(self.values("victron_day_yield_kwh", now), {(0,): 0.12})

    def test_sequence_wrap_and_day_started_during_refresh(self):
        now = at(22, 14)
        self.ask(0x1050, day(0, y=1), now)
        self.ask(0x1051, day(0, y=2), now)          # shifted by one meanwhile
        self.ask(0x1052, day(364, y=3), now)
        self.assertEqual(self.values("victron_day_yield_kwh", now), {(0,): 0.02, (1,): 0.03})

    def test_history_without_the_running_day_is_dropped(self):
        now = at(22, 14)
        self.ask(0x1051, day(237), now)
        self.assertEqual(self.r.days, {})
        self.ask(0x1050, day(237), now)
        self.ask(0x1051, day(238), now)             # newer than the known running day
        self.assertEqual(len(self.r.days), 1)

    def test_new_day_triggers_full_refresh(self):
        sent = []
        self.r.next_full = self.r.next_fast = 10000
        self.r.poll(sent.append, 100, "237")
        self.assertEqual(sent, [])
        self.r.poll(sent.append, 101, "238")
        self.assertEqual(sent, [ve.hex_get(ve.TOTAL)])

    def test_silence_is_counted_and_does_not_block(self):
        sent = []
        for mono in range(10, 24):
            self.r.poll(sent.append, mono, "238")
        self.assertEqual(sent[:3], [ve.hex_get(ve.TOTAL)] * 2 + [ve.hex_get(ve.DAY0)])
        self.assertGreaterEqual(self.r.failed, 1)

    def test_empty_day_stale_and_missing_values(self):
        now = at(22, 14)
        self.ask(0x1050, b"", now, flags=4)
        self.ask(0xEDDB, b"\x18\xfc", now)
        self.assertEqual(self.r.rows(now), [("victron_charger_temperature_celsius",
                                             "Internal temperature of the charger", {}, -10.0)])
        self.assertEqual(self.r.rows(now + ve.FAST_STALE + 1), [])
        self.ask(0xEDDB, b"\xff\x7f", now)
        self.assertEqual(self.r.rows(now), [])


if __name__ == "__main__":
    unittest.main()
