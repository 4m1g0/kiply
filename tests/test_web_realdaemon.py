"""Regression tests for defects found while driving the web UI against the REAL daemon (UI QA sessions).

Each test pins something the UI relies on and that only showed up with the real resolver / server, never with the mock."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kiply import config, db, resolver, timeutil  # noqa: E402

DAY = "2026-12-03"


def _meeting(conn, day, start, end, title, evidence, app="teams"):
    facets = {"app": "meeting", "track": "meeting", "meeting_app": app, "meeting": title}
    ctx = f"meeting|{app}|{title}"
    conn.execute(
        "INSERT INTO meetings(day, start_ts, end_ts, app, title, label, ctx_key, facets, evidence, closed)"
        " VALUES(?,?,?,?,?,?,?,?,?,1)",
        (day, start, end, app, title, f"Meeting · {title}", ctx, json.dumps(facets), json.dumps(evidence)))


class ActivitiesWeakFlag(unittest.TestCase):
    """SPEC 5.2: a meeting without title evidence is *weak* and the Assign view flags it as "check". The flag must reach the
    UI on the nodes of GET /api/activities (it was only on /api/day, so the Assign view could never show it)."""

    def test_meeting_nodes_carry_weak(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(os.path.join(tmp, "t.db"))
            try:
                ds, _ = timeutil.day_bounds(DAY)
                _meeting(conn, DAY, ds + 9 * 3600, ds + 10 * 3600, "Weekly review", ["mic", "speaker"])
                _meeting(conn, DAY, ds + 11 * 3600, ds + 12 * 3600, "Roadmap talk", ["title", "mic"])
                _meeting(conn, DAY, ds + 13 * 3600, ds + 14 * 3600, "Design review", ["manual"], app="manual")
                conn.commit()
                cfg = config.deep_merge(config.DEFAULTS, {})
                tree = resolver.activities_tree(conn, cfg, DAY, DAY)
            finally:
                conn.close()
        nodes = {n["label"]: n for g in tree["groups"] if g["app"] == "meeting" for n in g["nodes"]}
        self.assertEqual({k: v["weak"] for k, v in nodes.items()},
                         {"Weekly review": True, "Roadmap talk": False, "Design review": False})

    def test_foreground_nodes_have_no_weak_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(os.path.join(tmp, "t.db"))
            try:
                ds, _ = timeutil.day_bounds(DAY)
                conn.execute("INSERT INTO segments(day, start_ts, end_ts, kind, app, label, ctx_key, facets, title, row_key)"
                             " VALUES(?,?,?,?,?,?,?,?,?,?)",
                             (DAY, ds + 3600, ds + 7200, "active", "vscode", "VS Code · atlas", "vscode|project=atlas",
                              json.dumps({"app": "vscode", "project": "atlas", "track": "foreground"}), None, "k1"))
                conn.commit()
                cfg = config.deep_merge(config.DEFAULTS, {})
                tree = resolver.activities_tree(conn, cfg, DAY, DAY)
            finally:
                conn.close()
        node = tree["groups"][0]["nodes"][0]
        self.assertNotIn("weak", node)


if __name__ == "__main__":
    unittest.main()
