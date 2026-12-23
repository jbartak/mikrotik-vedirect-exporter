"""The exporter reads the simulated charger over a real TCP connection."""
import pathlib
import socket
import sys
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "demo")]
import simulator  # noqa: E402
import vedirect_exporter as ve  # noqa: E402


class EndToEnd(unittest.TestCase):
    def test_everything_is_read_and_only_get_is_sent(self):
        noon = time.mktime((2026, 6, 15, 13, 0, 0, 0, 0, -1))
        charger, log = simulator.replayed(noon), []

        def serve(server):
            client, _ = server.accept()
            with client:
                try:
                    simulator.serve_client(client, charger, 0.01, lambda: noon, log)
                except OSError:
                    pass

        with socket.create_server(("127.0.0.1", 0)) as server, \
                mock.patch.object(ve, "HEX_START", 0), mock.patch.object(ve.time, "time", lambda: noon):
            threading.Thread(target=serve, args=(server,), daemon=True).start()
            device = ve.Device({"host": "127.0.0.1", "port": server.getsockname()[1], "name": "Demo site"})
            threading.Thread(target=device.run, daemon=True).start()
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and len(set(log)) < len(ve.FULL_REGS):
                time.sleep(0.05)
            time.sleep(0.2)
            text = ve.render([device], noon)

        self.assertTrue(all(line.startswith(b":7") for line in log))
        self.assertEqual(device.bad, 0)
        self.assertEqual(device.registers.failed, 0)
        self.assertIn('victron_up{instance="127.0.0.1",name="Demo site"} 1\n', text)
        self.assertIn('model="BlueSolar MPPT 100/50 rev3"', text)
        self.assertIn("victron_setting_absorption_volts", text)
        self.assertEqual(text.count("\nvictron_day_yield_kwh{"), 31)
        names = [n for n, _ in ve.DAY_FIELDS.values()] + [n for n, _ in ve.TOTAL_FIELDS.values()]
        for name in names:
            if name != "victron_day_consumed_kwh":      # this model does not measure it
                self.assertIn("\n%s{" % name, text)


if __name__ == "__main__":
    unittest.main()
