"""The dashboard asks only for metrics the exporter has and is tied to no installation."""
import json
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def walk(node, key):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key:
                yield v
            yield from walk(v, key)
    elif isinstance(node, list):
        for item in node:
            yield from walk(item, key)


class Dashboard(unittest.TestCase):
    def setUp(self):
        self.board = json.loads((ROOT / "grafana" / "dashboard.json").read_text())
        self.source = (ROOT / "vedirect_exporter.py").read_text()

    def test_metrics_exist(self):
        names = set(re.findall(r"\b[a-z]+_[a-z_]+\b", " ".join(walk(self.board["panels"], "expr"))))
        names -= {"label_replace", "low_voltage"}
        self.assertGreater(len(names), 20)
        for name in names:
            self.assertIn('"%s"' % name, self.source)

    def test_datasource_is_a_variable(self):
        uids = {d["uid"] for d in walk(self.board, "datasource")}
        self.assertEqual(uids, {"${datasource}", "grafana"})


if __name__ == "__main__":
    unittest.main()
