"""Retention tests (SPEC 7.10, review item X10): ``purge`` (age based) and ``scrub`` (content based).

A real SQLite file in a temporary directory with the real schema; ``now`` is injected so no test depends on today's date.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from kiply import agent_sessions, config, db, proposals, retention, rules  # noqa: E402
from kiply.sessionizer import Sessionizer  # noqa: E402
from kiply.timeutil import day_bounds, local_day  # noqa: E402

DAY = 86400.0
NOW = day_bounds("2026-12-02")[0] + 12 * 3600  # noon, local
CFG = config.deep_merge(config.DEFAULTS, {})


def ago(days: float, *, hours: float = 0.0) -> float:
    """A timestamp ``days`` before NOW, at noon of that local day (``hours`` shifts it)."""
    return day_bounds(local_day(NOW - days * DAY))[0] + 12 * 3600 + hours * 3600


class DbCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "kiply.db"
        self.conn = db.connect(self.path)
        self.addCleanup(self.conn.close)
        agent_sessions.ensure_schema(self.conn)  # a module table (SPEC 1): the daemon makes it on the first hook event

    # -- inserts (only the NOT NULL columns, plus whatever a test needs)
    def seg(self, start, end=None, *, title=None, label="L", ctx="ctx", facets="{}"):
        end = start + 60 if end is None else end
        self.conn.execute("INSERT INTO segments(day,start_ts,end_ts,kind,app,label,ctx_key,facets,title) "
                          "VALUES(?,?,?,?,?,?,?,?,?)", (local_day(start), start, end, "active", "app", label, ctx, facets, title))

    def wspan(self, start, end=None, *, title=None, label="L", ctx="ctx", facets="{}"):
        end = start + 60 if end is None else end
        self.conn.execute("INSERT INTO window_spans(day,window_id,start_ts,end_ts,app,label,ctx_key,facets,title) "
                          "VALUES(?,?,?,?,?,?,?,?,?)", (local_day(start), "1", start, end, "app", label, ctx, facets, title))

    def tspan(self, start, end=None, *, url=None, domain=None, title=None, label=None, ctx=None, facets="{}"):
        end = start + 60 if end is None else end
        self.conn.execute("INSERT INTO tab_spans(day,instance,start_ts,end_ts,url,domain,title,label,ctx_key,facets) "
                          "VALUES(?,?,?,?,?,?,?,?,?,?)", (local_day(start), "i", start, end, url, domain, title, label, ctx, facets))

    def meeting(self, start, end=None, *, title="Call", label="Meeting", ctx="meeting|x", facets="{}", cal=None):
        end = start + 600 if end is None else end
        self.conn.execute("INSERT INTO meetings(day,start_ts,end_ts,app,title,label,ctx_key,facets,calendar_event,closed) "
                          "VALUES(?,?,?,?,?,?,?,?,?,1)", (local_day(start), start, end, "teams", title, label, ctx, facets, cal))

    def evid(self, ts, ref="r", *, label="L", repo=None, data="{}"):
        self.conn.execute("INSERT INTO evidence(day,ts,kind,ref,label,repo,data) VALUES(?,?,?,?,?,?,?)",
                          (local_day(ts), ts, "commit", ref, label, repo, data))

    def aspan(self, start, end=None, *, cwd="/home/me/projects/atlas", branch="task/apex-17-export"):
        """A Claude Code working span (agent_sessions; informative only)."""
        end = start + 900 if end is None else end
        self.conn.execute("INSERT INTO kiply_agent_spans(day,agent,session,cwd,repo_path,project,branch,start_ts,end_ts,closed)"
                          " VALUES(?,?,?,?,?,?,?,?,?,1)", (local_day(start), "claude-code", "ab" * 16, cwd, cwd,
                                                          cwd.rstrip("/").split("/")[-1], branch, start, end))

    def cache(self, key, fetched):
        self.conn.execute("INSERT INTO cache(key,value,fetched_at) VALUES(?,?,?)", (key, "v", fetched))

    def wp(self, wid, fetched, subject="s"):
        self.conn.execute("INSERT INTO wp_cache(id,subject,fetched_at) VALUES(?,?,?)", (wid, subject, fetched))

    def push(self, intervals=(), status="created"):
        cur = self.conn.execute(
            "INSERT INTO pushes(batch_id,created_at,spent_on,wp_id,hours,seconds,status) VALUES('b',?,?,1,1.0,3600,?)",
            (NOW, local_day(NOW), status))
        for a, b in intervals:
            self.conn.execute("INSERT INTO pushed_intervals(push_id,start_ts,end_ts) VALUES(?,?,?)", (cur.lastrowid, a, b))
        return cur.lastrowid

    def count(self, table: str) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]


# ----------------------------------------------------------------------------------------------------- purge


class PurgeTest(DbCase):
    def test_default_cutoff_is_retention_days_before_today(self):
        self.seg(ago(200))
        self.seg(ago(181))
        self.seg(ago(179))
        self.seg(ago(1))
        res = retention.purge(self.conn, CFG, now=NOW)
        self.assertEqual(res["before"], local_day(NOW - 180 * DAY))
        self.assertEqual(res["counts"]["segments"], 2)
        self.assertEqual(self.count("segments"), 2)
        self.assertFalse(res["dry_run"])

    def test_retention_days_comes_from_the_config(self):
        cfg = config.deep_merge(config.DEFAULTS, {"tracking": {"retention_days": 10}})
        self.seg(ago(11))
        self.seg(ago(9))
        res = retention.purge(self.conn, cfg, now=NOW)
        self.assertEqual(res["counts"]["segments"], 1)

    def test_explicit_day_is_an_exclusive_upper_bound(self):
        self.seg(ago(5))
        self.seg(ago(3))
        self.seg(ago(1))
        before = local_day(ago(3))
        res = retention.purge(self.conn, CFG, now=NOW, before_day=before)
        self.assertEqual(res["before"], before)
        self.assertEqual(res["counts"]["segments"], 1)  # the day named in before_day is kept
        self.assertEqual(self.count("segments"), 2)

    def test_boundary_rows(self):
        cutoff = day_bounds(local_day(ago(3)))[0]
        self.seg(cutoff - 60, cutoff)        # ends exactly at the cutoff: deleted
        self.seg(cutoff - 30, cutoff + 30)   # straddles it: kept
        self.seg(cutoff, cutoff + 60)        # starts at it: kept
        retention.purge(self.conn, CFG, now=NOW, before_day=local_day(ago(3)))
        self.assertEqual(self.count("segments"), 2)

    def test_a_row_across_the_cutoff_loses_its_older_part_so_pushed_time_never_becomes_pushable_again(self):
        from kiply import resolver  # noqa: PLC0415

        before = local_day(ago(3))
        cutoff = day_bounds(before)[0]
        self.seg(cutoff - 1800, cutoff + 1800)       # 23:30 -> 00:30 across the cutoff
        self.meeting(cutoff - 900, cutoff + 900)
        # pushed day by day, as the push does: the older half ends exactly at the cutoff
        self.push([(cutoff - 1800, cutoff), (cutoff, cutoff + 1800)])
        dry = retention.purge(self.conn, CFG, now=NOW, before_day=before, dry_run=True)
        self.assertEqual(self.conn.execute("SELECT start_ts FROM segments").fetchone()[0], cutoff - 1800)  # untouched
        res = retention.purge(self.conn, CFG, now=NOW, before_day=before)
        self.assertEqual(res["counts"], dry["counts"])
        self.assertEqual(res["counts"]["pushed_intervals"], 1)
        self.assertEqual([tuple(r) for r in self.conn.execute("SELECT day, start_ts, end_ts FROM segments")],
                         [(before, cutoff, cutoff + 1800)])
        self.assertEqual([tuple(r) for r in self.conn.execute("SELECT day, start_ts, end_ts FROM meetings")],
                         [(before, cutoff, cutoff + 900)])
        resolver.invalidate_caches()
        self.addCleanup(resolver.invalidate_caches)
        older = local_day(cutoff - 1)
        self.assertEqual(resolver.timeline_slices(self.conn, CFG, older), [])
        self.assertEqual(resolver.assigned_intervals(self.conn, CFG, older, before), [])
        kept = resolver.timeline_slices(self.conn, CFG, before)
        self.assertEqual((kept[0]["start"], kept[-1]["end"]), (cutoff, cutoff + 1800))
        self.assertTrue(all(s["pushed"] for s in kept))

    def test_todays_data_is_never_purged(self):
        for bad in (local_day(NOW), local_day(NOW + DAY), "2099-01-01"):
            with self.assertRaises(ValueError):
                retention.purge(self.conn, CFG, now=NOW, before_day=bad)

    def test_malformed_day_is_rejected(self):
        for bad in ("2026-1-1", "yesterday", "", "2026-12-01 ", "20261201", None, 5, "2026-12-01; DROP TABLE segments"):
            if bad is None:
                continue
            with self.assertRaises(ValueError):
                retention.purge(self.conn, CFG, now=NOW, before_day=bad)
        self.assertEqual(self.count("segments"), 0)

    def test_every_allowlisted_table_is_purged_by_age(self):
        old, new = ago(40), ago(1)
        self.seg(old)
        self.seg(new)
        self.meeting(old)
        self.meeting(new)
        self.evid(old, "a")
        self.evid(new, "b")
        self.wspan(old)
        self.wspan(new)
        self.tspan(old)
        self.tspan(new)
        self.aspan(old)
        self.aspan(new)
        res = retention.purge(self.conn, CFG, now=NOW, before_day=local_day(ago(10)))
        self.assertEqual(res["counts"], {"segments": 1, "meetings": 1, "evidence": 1, "pushed_intervals": 0,
                                         "window_spans": 1, "tab_spans": 1, "cache": 0, "wp_cache": 0, "kiply_agent_spans": 1})
        self.assertEqual(res["total"], 6)
        for t in ("segments", "meetings", "evidence", "window_spans", "tab_spans", "kiply_agent_spans"):
            self.assertEqual(self.count(t), 1, t)

    def test_a_claude_code_span_across_the_cutoff_is_clipped_like_a_meeting(self):
        cutoff = day_bounds(local_day(ago(10)))[0]
        self.aspan(cutoff - 1800, cutoff + 600)
        retention.purge(self.conn, CFG, now=NOW, before_day=local_day(ago(10)))
        row = self.conn.execute("SELECT start_ts, end_ts, day FROM kiply_agent_spans").fetchone()
        self.assertEqual((row[0], row[1], row[2]), (cutoff, cutoff + 600, local_day(ago(10))))

    def test_purge_works_on_a_database_that_never_had_a_claude_code_event(self):
        conn = db.connect(Path(self.tmp.name) / "fresh.db")
        self.addCleanup(conn.close)
        self.assertEqual(retention.purge(conn, CFG, now=NOW, dry_run=True)["counts"]["kiply_agent_spans"], 0)
        self.assertEqual(retention.scrub(conn, CFG, "atlas")["counts"]["kiply_agent_spans"], 0)

    def test_window_and_tab_inventory_has_its_own_shorter_retention(self):
        self.seg(ago(100))
        self.wspan(ago(100))
        self.wspan(ago(45))
        self.wspan(ago(20))
        self.tspan(ago(45))
        self.tspan(ago(20))
        res = retention.purge(self.conn, CFG, now=NOW)  # segments: 180 d; inventory: 30 d
        self.assertEqual(res["counts"]["segments"], 0)
        self.assertEqual(res["counts"]["window_spans"], 2)
        self.assertEqual(res["counts"]["tab_spans"], 1)
        self.assertEqual(self.count("window_spans"), 1)

    def test_inventory_never_outlives_the_main_cutoff_when_that_is_shorter(self):
        self.wspan(ago(20))
        self.wspan(ago(5))
        res = retention.purge(self.conn, CFG, now=NOW, before_day=local_day(ago(10)))
        self.assertEqual(res["counts"]["window_spans"], 1)

    def test_caches_use_fixed_ttls(self):
        self.cache("a", NOW - 8 * DAY)
        self.cache("b", NOW - 6 * DAY)
        self.wp(1, NOW - 31 * DAY)
        self.wp(2, NOW - 29 * DAY)
        res = retention.purge(self.conn, CFG, now=NOW)
        self.assertEqual((res["counts"]["cache"], res["counts"]["wp_cache"]), (1, 1))
        self.assertEqual([r[0] for r in self.conn.execute("SELECT key FROM cache")], ["b"])
        self.assertEqual([r[0] for r in self.conn.execute("SELECT id FROM wp_cache")], [2])

    def test_the_ledger_rules_and_manual_assignments_are_never_touched(self):
        pid = self.push([(ago(300), ago(300) + 600)], status="unknown")
        self.conn.execute("INSERT INTO rules(name,action,wp_id,clauses,created_at,updated_at) VALUES('r','assign',1,'[]',0,0)")
        self.conn.execute("INSERT INTO manual_assignments(start_ts,end_ts,action,wp_id,created_at) VALUES(?,?,'assign',1,0)",
                          (ago(400), ago(400) + 60))
        res = retention.purge(self.conn, CFG, now=NOW)
        self.assertEqual(res["counts"]["pushed_intervals"], 1)  # the interval goes, the push stays
        self.assertEqual(self.count("pushes"), 1)
        self.assertEqual(self.count("rules"), 1)
        self.assertEqual(self.count("manual_assignments"), 1)
        self.assertEqual(self.conn.execute("SELECT status FROM pushes WHERE id = ?", (pid,)).fetchone()[0], "unknown")

    def test_pushed_intervals_use_the_same_cutoff_as_the_segments(self):
        self.push([(ago(50), ago(50) + 600), (ago(5), ago(5) + 600)])
        # Default: segments keep 180 days, the window/tab inventory only 30. The ledger's intervals follow the segments.
        res = retention.purge(self.conn, CFG, now=NOW)
        self.assertEqual(res["counts"]["pushed_intervals"], 0)
        self.assertEqual(self.count("pushed_intervals"), 2)
        res = retention.purge(self.conn, CFG, now=NOW, before_day=local_day(ago(10)))
        self.assertEqual(res["counts"]["pushed_intervals"], 1)
        self.assertEqual(self.count("pushed_intervals"), 1)

    def test_purge_tables_are_exactly_the_allowlist(self):
        self.assertEqual(set(retention.PURGE_TABLES), {"segments", "meetings", "evidence", "pushed_intervals", "window_spans",
                                                        "tab_spans", "cache", "wp_cache", "kiply_agent_spans"})
        for protected in ("pushes", "rules", "manual_assignments", "meta"):
            self.assertNotIn(protected, retention.PURGE_TABLES)

    def test_dry_run_counts_but_deletes_nothing(self):
        self.seg(ago(200))
        self.wspan(ago(100))
        self.cache("a", NOW - 9 * DAY)
        res = retention.purge(self.conn, CFG, now=NOW, dry_run=True)
        self.assertTrue(res["dry_run"])
        self.assertFalse(res["vacuumed"])
        self.assertEqual((res["counts"]["segments"], res["counts"]["window_spans"], res["counts"]["cache"]), (1, 1, 1))
        self.assertEqual(res["total"], 3)
        self.assertEqual((self.count("segments"), self.count("window_spans"), self.count("cache")), (1, 1, 1))
        real = retention.purge(self.conn, CFG, now=NOW)
        self.assertEqual(real["counts"], res["counts"])

    def test_a_real_purge_vacuums_and_a_cheap_one_does_not(self):
        self.seg(ago(200))
        res = retention.purge(self.conn, CFG, now=NOW)
        self.assertTrue(res["vacuumed"])
        self.seg(ago(200))
        res = retention.purge(self.conn, CFG, now=NOW, vacuum=False)
        self.assertFalse(res["vacuumed"])
        self.assertEqual(res["counts"]["segments"], 1)

    def test_purging_is_idempotent(self):
        self.seg(ago(200))
        self.assertEqual(retention.purge(self.conn, CFG, now=NOW)["total"], 1)
        self.assertEqual(retention.purge(self.conn, CFG, now=NOW)["total"], 0)

    def test_deleted_text_does_not_linger_in_the_database_file(self):
        marker = "ZZ-LINGERING-TITLE-ZZ"
        for i in range(20):
            self.seg(ago(300) + i, title=marker, label=marker, facets=json.dumps({"title": marker}))
        retention.purge(self.conn, CFG, now=NOW)
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for suffix in ("", "-wal"):
            p = Path(str(self.path) + suffix)
            if p.exists():
                self.assertNotIn(marker.encode(), p.read_bytes(), suffix)

    def test_unpushed_assigned_seconds_is_reported_from_the_injected_resolver(self):
        calls = []

        def resolver(conn, cfg, day):
            calls.append((conn is self.conn, cfg is CFG, day))
            return 7200.0

        res = retention.purge(self.conn, CFG, now=NOW, before_day=local_day(ago(3)), unpushed_assigned_s=resolver)
        self.assertEqual(res["unpushed_assigned_s"], 7200.0)
        self.assertEqual(calls, [(True, True, local_day(ago(3)))])
        dry = retention.purge(self.conn, CFG, now=NOW, dry_run=True, unpushed_assigned_s=lambda *a: 1.5)
        self.assertEqual(dry["unpushed_assigned_s"], 1.5)

    def test_a_failing_resolver_does_not_block_maintenance(self):
        self.seg(ago(200))

        def boom(*a):
            raise RuntimeError("resolver down")

        res = retention.purge(self.conn, CFG, now=NOW, unpushed_assigned_s=boom)
        self.assertIsNone(res["unpushed_assigned_s"])
        self.assertEqual(res["counts"]["segments"], 1)
        self.assertIsNone(retention.purge(self.conn, CFG, now=NOW)["unpushed_assigned_s"])

    def test_an_error_rolls_everything_back(self):
        self.seg(ago(200))
        self.conn.execute("DROP TABLE wp_cache")  # the last table of the allowlist fails
        with self.assertRaises(sqlite3.OperationalError):
            retention.purge(self.conn, CFG, now=NOW)
        self.assertEqual(self.count("segments"), 1)
        self.assertFalse(self.conn.in_transaction)

    def test_inside_the_callers_transaction_purge_neither_commits_nor_vacuums(self):
        self.seg(ago(200))
        self.conn.execute("BEGIN IMMEDIATE")
        res = retention.purge(self.conn, CFG, now=NOW)
        self.assertTrue(self.conn.in_transaction)
        self.assertFalse(res["vacuumed"])
        self.conn.execute("ROLLBACK")
        self.assertEqual(self.count("segments"), 1)

    def test_uses_the_real_clock_when_now_is_not_given(self):
        self.seg(ago(10_000))
        self.assertEqual(retention.purge(self.conn, CFG, dry_run=True)["counts"]["segments"], 1)

    def test_purge_never_logs_or_returns_stored_text(self):
        self.seg(ago(200), title="SECRET-T", label="SECRET-L")
        res = retention.purge(self.conn, CFG, now=NOW)
        self.assertNotIn("SECRET", json.dumps(res))


# ----------------------------------------------------------------------------------------------------- scrub


class ScrubTest(DbCase):
    def test_match_length_is_validated(self):
        for bad in ("", " ", "a", " a ", "x" * 201, None, 5, ["ab"]):
            with self.assertRaises(ValueError):
                retention.scrub(self.conn, CFG, bad)
        retention.scrub(self.conn, CFG, "ab")
        retention.scrub(self.conn, CFG, "x" * 200)

    def test_segments_are_neutralised_by_title_label_ctx_key_and_facets(self):
        self.seg(ago(1), title="Secret Plan - editor")
        self.seg(ago(1) + 100, label="Terminal · /home/me/secret-project")
        self.seg(ago(1) + 200, ctx="terminal|cwd=/home/me/secret-project")
        self.seg(ago(1) + 300, facets=json.dumps({"cwd": "/home/me/secret-project"}))
        self.seg(ago(1) + 400, title="harmless")
        res = retention.scrub(self.conn, CFG, "secret")
        self.assertEqual(res["counts"]["segments"], 4)
        self.assertEqual((res["neutralised"], res["deleted"]), (4, 0))
        # PRV-002: the rows stay (same id, start and end) as the private activity; only "harmless" keeps its text
        rows = self.conn.execute("SELECT app, label, ctx_key, title, facets, start_ts, end_ts FROM segments ORDER BY start_ts").fetchall()
        self.assertEqual(len(rows), 5)
        for r in rows[:4]:
            self.assertEqual((r["app"], r["label"], r["ctx_key"], r["title"]), ("private", "Private", "private", None))
            self.assertEqual(json.loads(r["facets"]), {"app": "private", "track": "foreground"})
            self.assertEqual(r["end_ts"] - r["start_ts"], 60)
        self.assertEqual(rows[4]["title"], "harmless")

    def test_every_table_with_user_text_is_scrubbed(self):
        t = ago(1)
        self.wspan(t, title="topsecret doc")
        self.tspan(t, url="https://x.example/topsecret", domain="x.example")
        self.tspan(t + 100, domain="topsecret.example")
        self.tspan(t + 200, title="TopSecret page")
        self.meeting(t, title="TopSecret sync")
        self.meeting(t + 1000, title="ok", cal=json.dumps({"title": "TopSecret planning"}))
        self.evid(t, "e1", label="fix topsecret bug")
        self.evid(t, "e2", repo="/home/me/topsecret")
        self.evid(t, "e3", data=json.dumps({"subject": "topsecret"}))
        self.evid(t, "/repo/topsecret:abc123")
        self.aspan(t, cwd="/home/me/projects/topsecret")
        self.aspan(t + 1000, branch="task/topsecret-merge")
        self.aspan(t + 2000)
        res = retention.scrub(self.conn, CFG, "topsecret")
        self.assertEqual(res["counts"], {"segments": 0, "window_spans": 1, "tab_spans": 3, "meetings": 2, "evidence": 4,
                                         "cache": 0, "proposals": 0, "undo_log": 0, "kiply_agent_spans": 2})
        # inventory, evidence and Claude Code spans go (they are never time); meetings are kept as time
        self.assertEqual((res["deleted"], res["neutralised"]), (10, 2))
        self.assertEqual([r[0] for r in self.conn.execute("SELECT branch FROM kiply_agent_spans")], ["task/apex-17-export"])

    def test_matching_is_case_insensitive_for_ascii_and_a_substring(self):
        self.seg(ago(1), title="Quarterly REPORT draft")
        self.seg(ago(1) + 100, title="unrelated")
        self.assertEqual(retention.scrub(self.conn, CFG, "report")["counts"]["segments"], 1)

    def test_like_wildcards_in_the_match_are_literal(self):
        self.seg(ago(1), title="growth 100% sure")
        self.seg(ago(1) + 100, title="growth 1000 sure")
        self.seg(ago(1) + 200, title="a_b")
        self.seg(ago(1) + 300, title="axb")
        self.seg(ago(1) + 400, title="back\\slash")
        self.seg(ago(1) + 500, title="back-slash")
        self.assertEqual(retention.scrub(self.conn, CFG, "100%")["counts"]["segments"], 1)
        self.assertEqual(retention.scrub(self.conn, CFG, "a_b")["counts"]["segments"], 1)
        self.assertEqual(retention.scrub(self.conn, CFG, "k\\s")["counts"]["segments"], 1)
        self.assertEqual([r[0] for r in self.conn.execute("SELECT title FROM segments WHERE title IS NOT NULL ORDER BY start_ts")],
                         ["growth 1000 sure", "axb", "back-slash"])

    def test_a_percent_only_match_does_not_wipe_everything(self):
        self.seg(ago(1), title="one")
        self.seg(ago(1) + 100, title="two")
        res = retention.scrub(self.conn, CFG, "%%")
        self.assertEqual((res["deleted"], res["neutralised"]), (0, 0))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM segments WHERE title IS NOT NULL").fetchone()[0], 2)

    def test_text_inside_json_is_found_in_every_encoding_the_modules_use(self):
        text = 'reunión "Q4"'
        self.seg(ago(1), facets=json.dumps({"x": text}))                    # json module default: ó and \"
        self.seg(ago(1) + 100, facets=json.dumps({"x": text}, ensure_ascii=False))
        self.evid(ago(1), "p", data=json.dumps({"s": text}, separators=(",", ":")))
        self.seg(ago(1) + 200, facets=json.dumps({"x": "other"}))
        res = retention.scrub(self.conn, CFG, text)
        self.assertEqual((res["counts"]["segments"], res["counts"]["evidence"]), (2, 1))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM segments WHERE ctx_key = 'private'").fetchone()[0], 2)

    def test_non_ascii_text_is_matched_in_plain_columns(self):
        self.seg(ago(1), title="Reunión trimestral")
        self.assertEqual(retention.scrub(self.conn, CFG, "reunión")["counts"]["segments"], 1)

    def test_the_ledger_rules_and_manual_assignments_are_never_scrubbed(self):
        self.push()
        self.conn.execute("UPDATE pushes SET comment = 'topsecret work', wp_subject = 'topsecret'")
        self.conn.execute("INSERT INTO rules(name,action,wp_id,clauses,comment,created_at,updated_at) "
                          "VALUES('topsecret','assign',1,'[{\"app\":\"topsecret\"}]','topsecret',0,0)")
        self.conn.execute("INSERT INTO manual_assignments(start_ts,end_ts,action,wp_id,comment,created_at) "
                          "VALUES(1,2,'assign',1,'topsecret',0)")
        self.seg(ago(1), title="topsecret")
        res = retention.scrub(self.conn, CFG, "topsecret")
        self.assertEqual(res["neutralised"], 1)
        self.assertEqual((self.count("pushes"), self.count("rules"), self.count("manual_assignments")), (1, 1, 1))
        self.assertEqual(self.conn.execute("SELECT name FROM rules").fetchone()[0], "topsecret")  # user data: left alone

    def test_manual_meeting_blocks_are_included(self):
        self.conn.execute("INSERT INTO meetings(day,start_ts,end_ts,app,title,label,ctx_key,evidence,closed) "
                          "VALUES(?,?,?,?,?,?,?,?,1)", (local_day(ago(1)), ago(1), ago(1) + 60, "manual", "topsecret review",
                                                       "Meeting · topsecret review", "meeting|manual|x", '["manual"]'))
        res = retention.scrub(self.conn, CFG, "topsecret")
        self.assertEqual(res["counts"]["meetings"], 1)
        row = self.conn.execute("SELECT * FROM meetings").fetchone()  # the block stays as time: only its text goes
        self.assertEqual((row["start_ts"], row["end_ts"], row["app"], row["closed"]), (ago(1), ago(1) + 60, "manual", 1))
        self.assertNotIn("secret", " ".join(str(row[k]) for k in row.keys()).lower())

    def test_nothing_to_delete_is_fine_and_the_match_is_never_echoed(self):
        res = retention.scrub(self.conn, CFG, "does-not-exist-anywhere")
        self.assertEqual((res["deleted"], res["neutralised"]), (0, 0))
        self.assertNotIn("does-not-exist", json.dumps(res))

    def test_scrubbed_text_does_not_linger_in_the_database_file(self):
        marker = "ZZ-SCRUB-LINGER-ZZ"
        for i in range(30):
            self.seg(ago(1) + i, title=marker + str(i), facets=json.dumps({"title": marker}))
        retention.scrub(self.conn, CFG, marker)
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for suffix in ("", "-wal"):
            p = Path(str(self.path) + suffix)
            if p.exists():
                self.assertNotIn(marker.encode(), p.read_bytes(), suffix)

    def test_secure_delete_is_switched_on_even_for_a_connection_that_lacks_it(self):
        raw = sqlite3.connect(str(self.path), isolation_level=None)
        self.addCleanup(raw.close)
        raw.execute("PRAGMA secure_delete=OFF")
        raw.execute("INSERT INTO segments(day,start_ts,end_ts,kind,app,label,ctx_key,title) "
                    "VALUES('2026-12-01',1,2,'active','a','l','c','ZZ-RAW-ZZ')")
        retention.scrub(raw, CFG, "ZZ-RAW-ZZ")
        self.assertEqual(raw.execute("PRAGMA secure_delete").fetchone()[0], 1)
        raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for suffix in ("", "-wal"):
            p = Path(str(self.path) + suffix)
            if p.exists():
                self.assertNotIn(b"ZZ-RAW-ZZ", p.read_bytes(), suffix)

    def test_an_error_rolls_the_scrub_back(self):
        self.seg(ago(1), title="topsecret")
        self.conn.execute("DROP TABLE evidence")
        with self.assertRaises(sqlite3.OperationalError):
            retention.scrub(self.conn, CFG, "topsecret")
        self.assertEqual(self.conn.execute("SELECT title FROM segments").fetchone()[0], "topsecret")
        self.assertFalse(self.conn.in_transaction)

    def test_inside_the_callers_transaction_scrub_does_not_commit(self):
        self.seg(ago(1), title="topsecret")
        self.conn.execute("BEGIN IMMEDIATE")
        retention.scrub(self.conn, CFG, "topsecret")
        self.assertTrue(self.conn.in_transaction)
        self.conn.execute("ROLLBACK")
        self.assertEqual(self.conn.execute("SELECT title FROM segments").fetchone()[0], "topsecret")

    def test_scrub_tables_cover_every_column_that_can_hold_user_text(self):
        cols = {t: {r[1] for r in self.conn.execute(f"PRAGMA table_info({t})")} for t in retention.SCRUB_TABLES}
        for table, scrubbed in retention._SCRUB_COLUMNS.items():
            self.assertTrue(set(scrubbed) <= cols[table], table)
        for table, name in (("segments", "title"), ("window_spans", "title"), ("tab_spans", "url"), ("tab_spans", "title"),
                            ("meetings", "title"), ("meetings", "calendar_event"), ("evidence", "data")):
            self.assertIn(name, retention._SCRUB_COLUMNS[table])


# ------------------------------------------------------------------------- scrub keeps time (PRV-002), covers cache


def tracked(conn, table: str) -> float:
    return conn.execute("SELECT COALESCE(SUM(end_ts - start_ts), 0) FROM " + table).fetchone()[0]


class ScrubKeepsTimeTest(DbCase):
    """PRV-002: the Settings dialogs promise 'time totals stay; only the text is removed'. Scrub used to DELETE the
    segments and meetings, i.e. billable time."""

    def seed_day(self):
        t = ago(1)
        self.seg(t, t + 600, title="github.com/acme/topsecret/pull/5", ctx="chrome|domain=github.com",
                 facets=json.dumps({"app": "chrome", "domain": "github.com", "title": "topsecret"}))
        self.seg(t + 600, t + 900, title="other", ctx="vscode|project=atlas")
        self.conn.execute("INSERT INTO segments(day,start_ts,end_ts,kind,app,label,ctx_key,facets) "
                          "VALUES(?,?,?,'idle','idle','Idle','idle','{}')", (local_day(t), t + 900, t + 1000))
        self.conn.execute("INSERT INTO segments(day,start_ts,end_ts,kind,app,label,ctx_key,facets) "
                          "VALUES(?,?,?,'locked','locked','Locked','locked','{}')", (local_day(t), t + 1000, t + 1100))
        self.meeting(t + 2000, t + 3000, title="topsecret sync", label="Meeting · topsecret sync",
                     ctx="meeting|teams|topsecret sync", facets=json.dumps({"app": "meeting", "meeting": "topsecret sync"}))
        self.wspan(t, t + 600, title="topsecret doc")
        self.tspan(t, t + 600, url="https://github.com/acme/topsecret/pull/5", domain="github.com")

    def test_the_tracked_seconds_of_segments_and_meetings_do_not_change(self):
        self.seed_day()
        seg_before, mt_before = tracked(self.conn, "segments"), tracked(self.conn, "meetings")
        ids_before = [r[0] for r in self.conn.execute("SELECT id FROM segments ORDER BY id")]
        res = retention.scrub(self.conn, CFG, "topsecret")
        self.assertGreater(res["neutralised"], 0)
        self.assertEqual((tracked(self.conn, "segments"), tracked(self.conn, "meetings")), (seg_before, mt_before))
        self.assertEqual([r[0] for r in self.conn.execute("SELECT id FROM segments ORDER BY id")], ids_before)
        self.assertEqual(res["neutralised_s"], 600 + 1000)
        self.assertEqual(self.count("window_spans") + self.count("tab_spans"), 0, "inventory is deleted: it is never a total")

    def test_idle_and_locked_rows_and_unrelated_rows_are_left_alone(self):
        self.seed_day()
        retention.scrub(self.conn, CFG, "ed")  # matches 'Idle', 'Locked' and more: those have no user text
        kinds = {r["kind"]: (r["app"], r["label"]) for r in self.conn.execute("SELECT * FROM segments")}
        self.assertEqual(kinds["idle"], ("idle", "Idle"))
        self.assertEqual(kinds["locked"], ("locked", "Locked"))

    def test_the_neutralised_rows_carry_no_residue_of_the_text(self):
        self.seed_day()
        self.conn.execute("UPDATE segments SET window_id='7', wm_class='topsecret-app', app_id='topsecret', pid=42,"
                          " row_key='abc'")
        retention.scrub(self.conn, CFG, "topsecret")
        row = self.conn.execute("SELECT * FROM segments WHERE ctx_key = 'private'").fetchone()
        self.assertEqual((row["window_id"], row["wm_class"], row["app_id"], row["pid"]), (None, None, None, None))
        self.assertNotEqual(row["row_key"], "abc")  # a fresh identity: no later sample can continue this row and write text back
        keys = [r[0] for r in self.conn.execute("SELECT row_key FROM segments WHERE ctx_key = 'private'")]
        self.assertEqual(len(keys), len(set(keys)))
        m = self.conn.execute("SELECT * FROM meetings").fetchone()
        self.assertEqual((m["title"], m["calendar_event"]), (None, None))
        self.assertEqual(json.loads(m["facets"]), {"app": "meeting", "track": "meeting"})
        self.assertEqual((m["start_ts"], m["end_ts"], m["closed"]), (ago(1) + 2000, ago(1) + 3000, 1))

    def test_a_dry_run_changes_nothing_and_reports_the_seconds(self):
        self.seed_day()
        before = [tuple(r) for r in self.conn.execute("SELECT * FROM segments ORDER BY id")]
        res = retention.scrub(self.conn, CFG, "topsecret", dry_run=True)
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["neutralised_s"], 1600)
        self.assertEqual((res["counts"]["segments"], res["counts"]["meetings"]), (1, 1))
        self.assertEqual([tuple(r) for r in self.conn.execute("SELECT * FROM segments ORDER BY id")], before)
        self.assertEqual((self.count("window_spans"), self.count("tab_spans"), self.count("meetings")), (1, 1, 1))
        self.assertNotIn("topsecret", json.dumps(res))

    def test_titles_mode_keeps_the_context_and_removes_only_the_title_and_url(self):
        """no_title_domains / no_title_apps keep the domain as the context: only titles and URLs are text to remove."""
        self.seed_day()
        self.conn.execute("UPDATE segments SET facets = ? WHERE ctx_key = 'chrome|domain=github.com'",
                          (json.dumps({"app": "chrome", "domain": "github.com", "title": "topsecret",
                                       "url": "https://github.com/acme/topsecret/pull/5", "page_title": "Pull request 5"}),))
        res = retention.scrub(self.conn, CFG, "github.com", mode="titles")
        row = self.conn.execute("SELECT * FROM segments WHERE ctx_key = 'chrome|domain=github.com'").fetchone()
        self.assertEqual(row["title"], None)
        self.assertEqual(json.loads(row["facets"]), {"app": "chrome", "domain": "github.com"})
        t = self.conn.execute("SELECT * FROM tab_spans").fetchone()
        self.assertEqual((t["url"], t["title"], t["domain"]), (None, None, "github.com"))
        self.assertGreaterEqual(res["counts"]["segments"], 1)
        self.assertEqual(res["deleted"], 0)
        self.assertEqual(self.conn.execute("SELECT title FROM segments WHERE title = 'other'").fetchone()[0], "other")
        with self.assertRaises(ValueError):
            retention.scrub(self.conn, CFG, "github.com", mode="everything")


class ScrubCacheAndLeftoversTest(DbCase):
    """SEC-04 / PRV-006: the generic cache holds PR titles and URLs, calendar event titles and git scan marks."""

    def put(self, key, value):
        self.conn.execute("INSERT OR REPLACE INTO cache(key,value,fetched_at) VALUES(?,?,?)", (key, value, NOW))

    def test_cache_rows_are_removed_by_key_and_by_value(self):
        self.put("gh:pr:https://github.com/acme/topsecretproject/pull/5",
                 json.dumps({"ok": True, "info": {"branch": "x", "title": "Rename things"}}))
        self.put("gh:pr:https://github.com/acme/other/pull/6",
                 json.dumps({"ok": True, "info": {"branch": "y", "title": "Rename topsecretproject internals"}}))
        self.put("ics:feed:abc", json.dumps({"occ": [{"title": "Meeting about topsecretproject"}]}, separators=(",", ":")))
        self.put("git:scan:/home/me/topsecretproject:2026-12-01", "1")
        self.put("gh:pr:https://github.com/acme/harmless/pull/7", json.dumps({"ok": True, "info": {"title": "Fix typo"}}))
        res = retention.scrub(self.conn, CFG, "topsecretproject")
        self.assertEqual(res["counts"]["cache"], 4)
        self.assertEqual([r[0] for r in self.conn.execute("SELECT key FROM cache")], ["gh:pr:https://github.com/acme/harmless/pull/7"])

    def test_cache_values_with_non_ascii_text_are_found_in_their_escaped_form(self):
        self.put("ics:feed:u", json.dumps({"occ": [{"title": "Reunión confidencial"}]}))  # stored as Reunión
        self.put("ics:feed:v", json.dumps({"occ": [{"title": "Reunión confidencial"}]}, ensure_ascii=False))
        self.put("ics:feed:w", json.dumps({"occ": [{"title": "Almuerzo"}]}))
        self.assertEqual(retention.scrub(self.conn, CFG, "reunión")["counts"]["cache"], 2)

    def test_the_text_does_not_stay_in_the_files_after_a_cache_scrub(self):
        marker = "ZZ-CACHE-MARKER-ZZ"
        for i in range(20):
            self.put(f"gh:pr:https://x.example/{marker}/{i}", json.dumps({"title": marker}))
        retention.scrub(self.conn, CFG, marker)
        for suffix in ("", "-wal"):
            p = Path(str(self.path) + suffix)
            if p.exists():
                self.assertNotIn(marker.encode(), p.read_bytes(), suffix)

    def test_rules_assignments_and_the_ledger_are_reported_not_removed(self):
        self.conn.execute("INSERT INTO rules(name,action,wp_id,clauses,comment,created_at,updated_at) "
                          "VALUES('Teams · Ana García','assign',1,'[{\"app\":\"teams\",\"chat\":\"Ana Garc\\u00eda\"}]',NULL,0,0)")
        self.conn.execute("INSERT INTO rules(name,action,wp_id,clauses,comment,created_at,updated_at) "
                          "VALUES('plain','assign',1,'[{\"app\":\"vscode\"}]','about ana garcía',0,0)")
        self.conn.execute("INSERT INTO rules(name,action,wp_id,clauses,created_at,updated_at) "
                          "VALUES('unrelated','assign',1,'[{\"app\":\"vscode\"}]',0,0)")
        self.conn.execute("INSERT INTO manual_assignments(start_ts,end_ts,action,wp_id,comment,created_at) "
                          "VALUES(1,2,'assign',1,'call with Ana García',0)")
        self.push()
        self.conn.execute("UPDATE pushes SET comment = 'Ana García review'")
        res = retention.scrub(self.conn, CFG, "ana garcía")
        left = res["matched_not_removed"]
        self.assertEqual(sorted(left["rules"]), [1, 2])
        self.assertEqual((left["manual_assignments"], left["pushes"]), (1, 1))
        self.assertNotIn("Ana", json.dumps(res))
        self.assertEqual(self.count("rules"), 3)  # nothing of the user's own data was rewritten

    def test_a_branch_link_names_its_repository_and_branch_outside_the_clauses(self):
        # the clauses were edited since; until_branch still holds the repository path and the branch name
        self.conn.execute("INSERT INTO rules(name,action,wp_id,clauses,until_branch,created_at,updated_at) VALUES('b','assign',4217,"
                          "'[{\"app\":\"vscode\"}]','{\"repo_path\":\"/home/u/projects/atlas\",\"branch\":\"task/apex-17-export\"}',0,0)")
        res = retention.scrub(self.conn, CFG, "apex-17-export", dry_run=True)
        self.assertEqual(res["matched_not_removed"]["rules"], [1])


class ScrubCopiesKeptByOtherModulesTest(DbCase):
    """Claude's proposals (clause, label, rationale) and the undo records of the rules an assignment created hold the same
    text: both used to survive a scrub without a word."""

    def propose(self, clause, label="Label", rationale="Why", day="2026-12-01"):
        payload = {"day": day, "scope": "day", "clause": clause, "window": None, "action": "assign", "wp_id": 4217,
                   "label": label, "rationale": rationale, "confidence": 0.8}
        return proposals.create(self.conn, "assign", [payload], NOW)[0]["id"]

    def test_proposals_are_deleted_by_clause_label_and_rationale_in_both_modes(self):
        self.propose({"app": "chrome", "domain": "topsecret.example"})
        self.propose({"app": "vscode", "project": "atlas"}, label="Reunión topsecret")
        self.propose({"app": "vscode", "project": "harbor"}, rationale="went to APEX-17 like the topsecret call")
        keep = self.propose({"app": "vscode", "project": "harbor"}, day="2026-12-02")
        dry = retention.scrub(self.conn, CFG, "topsecret", dry_run=True)
        self.assertEqual((dry["counts"]["proposals"], dry["deleted"]), (3, 3))
        self.assertEqual(self.count("kiply_proposals"), 4)
        res = retention.scrub(self.conn, CFG, "topsecret")
        self.assertEqual((res["counts"]["proposals"], res["deleted"]), (3, 3))
        self.assertEqual([r[0] for r in self.conn.execute("SELECT id FROM kiply_proposals")], [keep])
        self.assertNotIn("topsecret", json.dumps(res))
        self.propose({"app": "chrome", "domain": "github.com"}, label="github.com/acme/atlas")
        self.assertEqual(retention.scrub(self.conn, CFG, "github.com", mode="titles")["counts"]["proposals"], 1)

    def test_non_ascii_text_in_a_proposal_is_found(self):
        self.propose({"app": "teams", "chat": "Ana García"})
        self.assertEqual(retention.scrub(self.conn, CFG, "ana garcía")["counts"]["proposals"], 1)

    def test_no_proposals_table_yet_is_fine_and_creates_none(self):
        self.assertEqual(retention.scrub(self.conn, CFG, "topsecret")["counts"]["proposals"], 0)
        self.assertFalse(self.conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'kiply_proposals'").fetchone())

    def test_the_undo_records_of_created_rules_are_dropped(self):
        self.assertEqual(retention.UNDO_LOG_KEY, rules._UNDO_LOG_KEY)
        secret = rules.upsert_rule_for_clauses(self.conn, clauses=[{"app": "chrome", "domain": "topsecret.example"}],
                                               action="assign", wp={"id": 4217, "subject": "APEX-17"}, now=NOW)
        accent = rules.upsert_rule_for_clauses(self.conn, clauses=[{"app": "teams", "chat": "Reunión TopSecret"}],
                                               action="assign", wp={"id": 4218, "subject": "harbor"}, now=NOW)
        other = rules.upsert_rule_for_clauses(self.conn, clauses=[{"app": "vscode", "project": "atlas"}],
                                              action="assign", wp={"id": 4219, "subject": "atlas"}, now=NOW)
        log = lambda: json.loads(self.conn.execute("SELECT value FROM meta WHERE key = ?",  # noqa: E731
                                                   (retention.UNDO_LOG_KEY,)).fetchone()[0])
        self.assertEqual(len(log()), 3)
        self.assertEqual(retention.scrub(self.conn, CFG, "topsecret", dry_run=True)["counts"]["undo_log"], 2)
        self.assertEqual(len(log()), 3)
        res = retention.scrub(self.conn, CFG, "topsecret")
        self.assertEqual((res["counts"]["undo_log"], res["deleted"]), (2, 2))
        self.assertEqual(list(log()), [str(other["created_rule_ids"][0])])
        self.assertNotIn("opsecret", self.conn.execute("SELECT value FROM meta WHERE key = ?",
                                                       (retention.UNDO_LOG_KEY,)).fetchone()[0].lower())
        self.assertEqual(sorted(res["matched_not_removed"]["rules"]),
                         sorted(secret["created_rule_ids"] + accent["created_rule_ids"]))  # the rules themselves stay
        # the Undo of an assignment whose record was dropped still takes its rule back
        out = rules.undo(self.conn, created_rule_ids=secret["created_rule_ids"], now=NOW + 1)
        self.assertEqual(out["deleted_rules"], 1)

    def test_a_missing_or_broken_undo_log_is_fine(self):
        self.assertEqual(retention.scrub(self.conn, CFG, "topsecret")["counts"]["undo_log"], 0)
        self.conn.execute("INSERT INTO meta(key, value) VALUES(?, 'not json topsecret')", (retention.UNDO_LOG_KEY,))
        self.assertEqual(retention.scrub(self.conn, CFG, "topsecret")["counts"]["undo_log"], 0)

    def test_matching_spans_are_the_foreground_time_that_is_turned_private(self):
        t = ago(1)
        self.seg(t, t + 600, title="topsecret plan")
        self.conn.execute("UPDATE segments SET window_id = '7'")
        self.seg(t + 600, t + 900, title="other")
        self.wspan(t + 900, t + 1000, title="topsecret in the background")
        self.assertEqual(retention.matching_spans(self.conn, "topsecret"), [(t, t + 600, "7")])
        retention.scrub(self.conn, CFG, "topsecret")
        self.assertEqual(retention.matching_spans(self.conn, "topsecret"), [])


class WalTruncationTest(DbCase):
    """PRV-004 / OPE-06: a checkpoint that cannot finish does not raise; it returns busy=1. The old page images
    (the scrubbed text) stay in the -wal file, and used to be reported as a clean success."""

    def setUp(self):
        super().setUp()
        self.patches = [mock.patch.object(retention, "WAL_ATTEMPTS", 1), mock.patch.object(retention, "WAL_BUSY_MS", 50)]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def hold_reader(self):
        reader = sqlite3.connect(str(self.path), isolation_level=None)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM segments").fetchone()
        self.addCleanup(reader.close)
        return reader

    def has(self, marker: bytes) -> dict:
        return {s or "db": marker in Path(str(self.path) + s).read_bytes()
                for s in ("", "-wal") if Path(str(self.path) + s).exists()}

    def seed(self, marker: str, n: int = 20) -> None:
        for i in range(n):
            self.seg(ago(1) + i, title=marker, facets=json.dumps({"title": marker}))

    def test_a_scrub_with_a_blocked_checkpoint_says_so_and_a_retry_finishes_the_job(self):
        marker = "ZZ-WAL-ONLY-ZZ"
        self.seed(marker)  # still only in the WAL
        reader = self.hold_reader()
        res = retention.scrub(self.conn, CFG, marker)
        self.assertIs(res["wal_truncated"], False)
        self.assertTrue(self.has(marker.encode()).get("-wal"), "the text is still on disk: the answer must not claim otherwise")
        reader.execute("ROLLBACK")
        self.assertIs(retention.retry_wal_truncate(self.conn), True)
        self.assertEqual(self.has(marker.encode()), {"db": False, "-wal": False})
        self.assertIsNone(retention.retry_wal_truncate(self.conn), "nothing is pending any more")

    def test_text_already_checkpointed_into_the_main_file_is_erased_by_the_retry(self):
        marker = "ZZ-MAIN-FILE-ZZ"
        self.seed(marker)
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # the text now lives in the main database file
        self.assertTrue(self.has(marker.encode())["db"])
        reader = self.hold_reader()
        res = retention.scrub(self.conn, CFG, marker)
        self.assertIs(res["wal_truncated"], False)
        reader.execute("ROLLBACK")
        self.assertIs(retention.retry_wal_truncate(self.conn), True)
        self.assertEqual(self.has(marker.encode()), {"db": False, "-wal": False})

    def test_without_a_reader_the_scrub_reports_a_clean_truncation(self):
        self.seed("ZZ-CLEAN-ZZ")
        res = retention.scrub(self.conn, CFG, "ZZ-CLEAN-ZZ")
        self.assertIs(res["wal_truncated"], True)
        self.assertIsNone(retention.retry_wal_truncate(self.conn))
        self.assertEqual(self.has(b"ZZ-CLEAN-ZZ"), {"db": False, "-wal": False})

    def test_purge_with_a_blocked_checkpoint_does_not_claim_a_vacuum(self):
        self.seg(ago(200))
        self.seg(ago(1))
        reader = self.hold_reader()
        res = retention.purge(self.conn, CFG, now=NOW)
        self.assertIs(res["wal_truncated"], False)
        self.assertIs(res["vacuumed"], False)
        reader.execute("ROLLBACK")
        self.assertIs(retention.retry_wal_truncate(self.conn), True)

    def test_the_wal_shrinks_after_the_vacuum_even_while_another_connection_stays_open(self):
        """OPE-06: VACUUM rewrites the whole database through the WAL; nothing truncated it afterwards, so the file stayed
        as large as the database for as long as the sessionizer's connection lived (which is the daemon's lifetime)."""
        keeper = Sessionizer._open(str(self.path))  # what the daemon keeps open
        self.addCleanup(keeper.close)
        pad = "x" * 2000
        self.conn.executemany("INSERT INTO segments(day,start_ts,end_ts,kind,app,label,ctx_key,facets,title) "
                              "VALUES(?,?,?,'active','a','l','c','{}',?)",
                              [(local_day(ago(1)), ago(1) + i, ago(1) + i + 0.5, pad) for i in range(4000)])
        self.seg(ago(200))
        res = retention.purge(self.conn, CFG, now=NOW)
        self.assertTrue(res["vacuumed"])
        self.assertIs(res["wal_truncated"], True)
        db_size = Path(self.path).stat().st_size
        wal_size = Path(str(self.path) + "-wal").stat().st_size
        self.assertGreater(db_size, 4_000_000)
        self.assertLess(wal_size, 200_000, f"the WAL stayed at {wal_size} bytes next to a {db_size} byte database")


if __name__ == "__main__":
    unittest.main()
