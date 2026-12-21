"""Claude Code sessions, informative only (``kiply hook``, ``POST /api/ingest/agent``, ``agent_sessions``, the Timeline lane,
the suggestion evidence and "Set up Claude Code").

Everything runs in temporary trees: a temporary HOME (so ``~/.claude/settings.json`` is never the real one), temporary config
and data directories, throw-away loopback servers on ephemeral ports. Example data is synthetic (Acme, repos atlas and harbor,
branch task/apex-17-export, APEX-17 = 4217).

Run: ``python3 -I -W error::ResourceWarning -m unittest discover -s tests -p 'test_agent_sessions.py'``
"""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

import test_suggest as TS  # noqa: E402  (fakes only: the module's test classes are not collected from an alias)
from serverkit import THU, Harness, at  # noqa: E402
from kiply import agent_sessions as AS, calendar_ics, claude_code as CC, cli, config, db, suggest, timeutil  # noqa: E402
from kiply.enrich import gitinfo  # noqa: E402
from kiply.enrich import hints as enrich_hints  # noqa: E402

SID = "5f0c4e6a-1b2c-4d3e-8f90-123456789abc"
PROMPT = 'PROMPT-SENTINEL add the CSV export \\ "quoted" {[ for Acme'
TRANSCRIPT = "/home/me/.claude/projects/atlas/TRANSCRIPT-SENTINEL.jsonl"
TOOL_SECRET = "TOOL-SENTINEL"
BRANCH = "task/apex-17-export"
SESSION_A = "a" * 32
SESSION_B = "b" * 32


def hook_input(event: str, cwd: str = "/home/me/projects/atlas", **extra) -> dict:
    """What Claude Code writes on the hook's stdin (fields as documented; the prompt, transcript and tool data included)."""
    out = {"session_id": SID, "transcript_path": TRANSCRIPT, "cwd": cwd, "permission_mode": "default", "hook_event_name": event}
    if event == "UserPromptSubmit":
        out["prompt"] = PROMPT
    if event == "PostToolUse":
        out.update(tool_name="Bash", tool_input={"command": f"echo {TOOL_SECRET}", "cwd": "/elsewhere"},
                   tool_response={"stdout": TOOL_SECRET * 3, "session_id": "not-this-one"})
    out.update(extra)
    return out


def chunks(data: bytes, n: int = 5):
    it = iter([data[i:i + n] for i in range(0, len(data), n)])
    return lambda: next(it, b"")


def make_repo(base: Path, name: str = "atlas", branch: str = BRANCH) -> Path:
    repo = base / name
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text(f"ref: refs/heads/{branch}\n")
    (repo / "src").mkdir()
    gitinfo.reset_caches()
    return repo


def set_branch(repo: Path, branch: str) -> None:
    head = repo / ".git" / "HEAD"
    head.write_text(f"ref: refs/heads/{branch}\n")
    st = head.stat()
    os.utime(head, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))  # a new stat signature, as a real checkout gives


# =========================================================================== the hook: stdin


class ScannerTest(unittest.TestCase):
    def test_takes_exactly_the_three_top_level_fields(self):
        for event in CC.HOOK_EVENTS:
            for n in (1, 3, 64, 1 << 16):
                got = CC.read_fields(chunks(json.dumps(hook_input(event)).encode(), n))
                self.assertEqual(got, {"session_id": SID, "cwd": "/home/me/projects/atlas", "hook_event_name": event})

    def test_nested_keys_with_the_same_names_are_never_taken(self):
        body = {"tool_input": {"cwd": "/evil", "session_id": "evil"}, "prompt": '"cwd": "/evil2"', "cwd": "/good",
                "session_id": "s", "hook_event_name": "PostToolUse"}
        self.assertEqual(CC.read_fields(chunks(json.dumps(body).encode(), 2)),
                         {"cwd": "/good", "session_id": "s", "hook_event_name": "PostToolUse"})

    def test_the_prompt_transcript_and_tool_values_are_never_decoded(self):
        decoded: list[str] = []
        real = json.loads

        def spy(raw, *a, **kw):
            decoded.append(raw.decode() if isinstance(raw, bytes) else raw)
            return real(raw, *a, **kw)

        for event in ("UserPromptSubmit", "PostToolUse"):
            with mock.patch.object(CC.json, "loads", spy):
                got = CC.read_fields(chunks(json.dumps(hook_input(event)).encode(), 7))
            self.assertEqual(got["hook_event_name"], event)
        joined = "\n".join(decoded)
        for sentinel in ("PROMPT-SENTINEL", "TRANSCRIPT-SENTINEL", TOOL_SECRET, "not-this-one", "/elsewhere"):
            self.assertNotIn(sentinel, joined)
        # an escape no JSON decoder accepts, inside the prompt: the value is stepped over, never parsed
        raw = (b'{"prompt": "bad \\q escape PROMPT-SENTINEL", "transcript_path": "\\x", "session_id": "s1", "cwd": "/p", '
               b'"hook_event_name": "Stop"}')
        self.assertEqual(CC.read_fields(chunks(raw)), {"session_id": "s1", "cwd": "/p", "hook_event_name": "Stop"})

    def test_reading_stops_once_the_fields_are_there(self):
        big = json.dumps(dict(hook_input("UserPromptSubmit"), prompt="x" * (4 << 20))).encode()
        served = []
        it = iter([big[i:i + 65536] for i in range(0, len(big), 65536)])

        def read():
            chunk = next(it, b"")
            served.append(len(chunk))
            return chunk

        self.assertEqual(CC.read_fields(read)["cwd"], "/home/me/projects/atlas")
        self.assertLessEqual(sum(served), 65536, "the 4 MiB prompt after the fields was never read")

    def test_anything_else_gives_nothing(self):
        for raw in (b"", b"not json", b"[1, 2]", b'{"cwd": 5, "session_id": null, "hook_event_name": []}',
                    b'{"session_id": "s"', b'{"x": "' + b"y" * (CC.MAX_SCAN + 10)):
            got = CC.read_fields(chunks(raw, 4096))
            self.assertFalse({"session_id", "cwd", "hook_event_name"} <= set(got), raw[:40])


# =========================================================================== the hook: one request, a hard budget, silence


class _Capture(http.server.BaseHTTPRequestHandler):
    got: list = []

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        type(self).got.append((self.path, dict(self.headers), body))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "11")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def log_message(self, *a):  # quiet
        pass


class HookRunTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = Path(tmp.name) / "cfg"
        self.cfg.mkdir(mode=0o700)
        self.token = "c" * 64

    def pair(self, port: int) -> None:
        (self.cfg / "extension.json").write_text(json.dumps({"url": f"http://127.0.0.1:{port}", "token": self.token}))

    def capture_server(self) -> int:
        _Capture.got = []
        srv = http.server.HTTPServer(("127.0.0.1", 0), _Capture)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def run_hook(self, payload: bytes, *, close: bool = True) -> tuple[int, float]:
        r, w = os.pipe()
        self.addCleanup(lambda: [_quiet_close(fd) for fd in (r, w)])
        os.write(w, payload)
        if close:
            os.close(w)
        out, err = io.StringIO(), io.StringIO()
        t0 = time.monotonic()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = CC.run_hook(stdin_fd=r, cfg_dir=self.cfg)
        elapsed = time.monotonic() - t0
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""), "the hook writes nothing")
        return rc, elapsed

    def test_one_request_with_only_time_event_folder_and_a_hashed_session(self):
        self.pair(self.capture_server())
        rc, elapsed = self.run_hook(json.dumps(hook_input("UserPromptSubmit")).encode())
        self.assertEqual(rc, 0)
        self.assertLess(elapsed, 0.3)
        self.assertEqual(len(_Capture.got), 1)
        path, headers, body = _Capture.got[0]
        self.assertEqual(path, "/api/ingest/agent")
        self.assertEqual(headers["X-Kiply-Token"], self.token)
        sent = json.loads(body)
        self.assertEqual(set(sent), {"v", "ts", "agent", "event", "cwd", "session"})
        self.assertEqual((sent["agent"], sent["event"], sent["cwd"]), ("claude-code", "UserPromptSubmit", "/home/me/projects/atlas"))
        self.assertRegex(sent["session"], r"^[0-9a-f]{32}$")
        salt = (self.cfg / CC.SALT_FILE).read_text().encode()
        self.assertEqual(sent["session"], CC.session_key(SID, salt))
        for secret in (SID, SID.replace("-", ""), "PROMPT-SENTINEL", "TRANSCRIPT-SENTINEL", TOOL_SECRET):
            self.assertNotIn(secret.encode(), body)
        self.assertEqual(stat.S_IMODE((self.cfg / CC.SALT_FILE).stat().st_mode), 0o600)

    def test_tool_events_send_nothing_of_the_tool(self):
        self.pair(self.capture_server())
        self.run_hook(json.dumps(hook_input("PostToolUse")).encode())
        body = _Capture.got[0][2]
        for secret in (TOOL_SECRET, "/elsewhere", "not-this-one", "Bash"):
            self.assertNotIn(secret.encode(), body)

    def test_the_session_hash_is_stable_per_salt_and_never_the_id(self):
        self.assertEqual(CC.session_key(SID, b"k" * 64), CC.session_key(SID, b"k" * 64))
        self.assertNotEqual(CC.session_key(SID, b"k" * 64), CC.session_key(SID, b"j" * 64))
        self.assertNotIn(SID.replace("-", "")[:16], CC.session_key(SID, b"k" * 64))

    def test_a_daemon_that_is_down_costs_nothing_and_exits_0(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]  # nothing listens there once closed
        self.pair(port)
        rc, elapsed = self.run_hook(json.dumps(hook_input("Stop")).encode())
        self.assertEqual(rc, 0)
        self.assertLess(elapsed, 0.3)

    def test_a_daemon_that_never_answers_cannot_hold_claude_code(self):
        hung = socket.socket()
        self.addCleanup(hung.close)
        hung.bind(("127.0.0.1", 0))
        hung.listen(8)  # the connection is accepted by the kernel; nobody ever reads or answers
        self.pair(hung.getsockname()[1])
        rc, elapsed = self.run_hook(json.dumps(hook_input("UserPromptSubmit")).encode())
        self.assertEqual(rc, 0)
        self.assertLess(elapsed, 0.3)

    def test_stdin_that_never_ends_cannot_hold_it_either(self):
        self.pair(self.capture_server())
        rc, elapsed = self.run_hook(json.dumps(hook_input("SessionEnd"))[:40].encode(), close=False)
        self.assertEqual(rc, 0)
        self.assertLess(elapsed, 0.3)
        self.assertEqual(_Capture.got, [])

    def test_nothing_is_sent_without_pairing_a_known_event_or_a_usable_folder(self):
        port = self.capture_server()
        self.assertEqual(self.run_hook(json.dumps(hook_input("Stop")).encode())[0], 0)  # no extension.json yet
        self.pair(port)
        for payload in (hook_input("PreToolUse"), hook_input("Notification"), hook_input("Stop", cwd="relative/path"),
                        hook_input("Stop", cwd="/a\nb"), {"hook_event_name": "Stop", "cwd": "/x"}):
            self.assertEqual(self.run_hook(json.dumps(payload).encode())[0], 0)
        self.assertEqual(_Capture.got, [])
        (self.cfg / "extension.json").write_text(json.dumps({"url": "http://198.51.100.7:8731", "token": self.token}))
        self.run_hook(json.dumps(hook_input("Stop")).encode())
        self.assertEqual(_Capture.got, [], "only a loopback daemon is ever contacted")

    def test_no_config_directory_means_no_salt_and_no_request(self):
        missing = self.cfg / "nope"
        rc = CC.run_hook(stdin_fd=_pipe_with(self, json.dumps(hook_input("Stop")).encode()), cfg_dir=missing)
        self.assertEqual(rc, 0)
        self.assertFalse(missing.exists())

    def test_every_failure_inside_is_swallowed(self):
        self.pair(self.capture_server())
        with mock.patch.object(CC, "_post", side_effect=KeyboardInterrupt), mock.patch.object(CC, "_drain", side_effect=OSError):
            self.assertEqual(self.run_hook(json.dumps(hook_input("Stop")).encode())[0], 0)

    def test_the_cli_entry_point_is_silent_and_always_0(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(CC, "run_hook", side_effect=RuntimeError("boom")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["hook"]), 0)
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))

    def test_as_claude_code_runs_it_with_a_large_prompt_and_no_daemon(self):
        home = self.cfg.parent / "home"
        home.mkdir()
        self.pair(_free_port())
        env = {"HOME": str(home), "KIPLY_CONFIG_DIR": str(self.cfg), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
        payload = json.dumps(dict(hook_input("UserPromptSubmit"), prompt=PROMPT * 20000)).encode()
        t0 = time.monotonic()
        proc = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv.pop(1)); "
                               "from kiply.cli import main; sys.exit(main())", str(ROOT), "hook"],
                              input=payload, capture_output=True, env=env, timeout=20)
        wall = time.monotonic() - t0
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, b"", b""))
        self.assertLess(wall, 3.0, "interpreter start included; the hook's own part is bounded by SEND_BUDGET_S")


def _quiet_close(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass


def _pipe_with(test: unittest.TestCase, data: bytes) -> int:
    r, w = os.pipe()
    os.write(w, data)
    os.close(w)
    test.addCleanup(_quiet_close, r)
    return r


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# =========================================================================== spans


class SpansTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.conn = db.connect(self.base / "t.db")
        self.addCleanup(self.conn.close)
        self.repo = make_repo(self.base / "projects")
        self.cwd = str(self.repo)
        self.t0 = at(THU, 10, 0)

    def ev(self, event: str, dt: float, *, session: str = SESSION_A, cwd: str | None = None) -> None:
        AS.record(self.conn, agent="claude-code", session=session, event=event, cwd=cwd or self.cwd, ts=self.t0 + dt)

    def spans(self) -> list[tuple]:
        return [(r[0] - self.t0, r[1] - self.t0, r[2], r[3], r[4]) for r in self.conn.execute(
            "SELECT start_ts, end_ts, closed, branch, session FROM kiply_agent_spans ORDER BY id")]

    def test_working_from_the_prompt_to_stop_with_tool_heartbeats(self):
        self.ev("SessionStart", -30)
        self.ev("UserPromptSubmit", 0)
        self.ev("PostToolUse", 60)
        self.ev("PostToolUse", 300)
        self.assertEqual(self.spans(), [(0, 300, 0, BRANCH, SESSION_A)], "open while Claude works")
        self.ev("Stop", 420)
        self.ev("SessionEnd", 3000)
        self.assertEqual(self.spans(), [(0, 420, 1, BRANCH, SESSION_A)], "idle after Stop: nothing stored")
        row = self.conn.execute("SELECT cwd, repo_path, project, day FROM kiply_agent_spans").fetchone()
        self.assertEqual(tuple(row), (self.cwd, os.path.realpath(self.cwd), "atlas", timeutil.local_day(self.t0)))

    def test_an_interrupted_answer_ends_at_its_last_event(self):
        self.ev("UserPromptSubmit", 0)
        self.ev("PostToolUse", 90)
        self.ev("UserPromptSubmit", 900)  # Esc sends no Stop: the next prompt closes it where it really ended
        self.ev("Stop", 960)
        self.assertEqual(self.spans(), [(0, 90, 1, BRANCH, SESSION_A), (900, 960, 1, BRANCH, SESSION_A)])
        self.ev("UserPromptSubmit", 2000)
        self.ev("PostToolUse", 2030)
        self.ev("SessionEnd", 5000)
        self.assertEqual(self.spans()[-1], (2000, 2030, 1, BRANCH, SESSION_A))

    def test_a_late_background_heartbeat_never_reopens_a_stopped_answer(self):
        self.ev("UserPromptSubmit", 0)
        self.ev("Stop", 100)
        self.ev("PostToolUse", 95)  # async: it can arrive after Stop
        self.assertEqual(self.spans(), [(0, 100, 1, BRANCH, SESSION_A)])
        self.ev("PostToolUse", 400)  # a background agent of the session working later is work again
        self.assertEqual(self.spans()[-1], (400, 400, 0, BRANCH, SESSION_A))

    def test_a_new_branch_or_folder_starts_a_new_span(self):
        self.ev("UserPromptSubmit", 0)
        self.ev("PostToolUse", 60)
        set_branch(self.repo, "task/apex-18-reconnect")
        self.ev("PostToolUse", 120)
        self.ev("PostToolUse", 180, cwd=str(self.repo / "src"))
        self.ev("Stop", 240, cwd=str(self.repo / "src"))
        self.assertEqual(self.spans(), [(0, 120, 1, BRANCH, SESSION_A), (120, 180, 1, "task/apex-18-reconnect", SESSION_A),
                                        (180, 240, 1, "task/apex-18-reconnect", SESSION_A)])

    def test_inactivity_closes_a_span_at_its_last_event(self):
        self.ev("UserPromptSubmit", 0)
        self.ev("PostToolUse", 50)
        later = 50 + AS.WORKING_TIMEOUT_S + 1
        self.ev("UserPromptSubmit", later, session=SESSION_B)  # any event closes stale spans of every session
        self.assertEqual(self.spans()[0], (0, 50, 1, BRANCH, SESSION_A))
        self.ev("PostToolUse", later + 10)
        self.assertEqual(self.spans()[-1], (later + 10, later + 10, 0, BRANCH, SESSION_A))

    def test_parallel_sessions_are_separate_spans(self):
        self.ev("UserPromptSubmit", 0)
        self.ev("UserPromptSubmit", 30, session=SESSION_B)
        self.ev("Stop", 100)
        self.ev("Stop", 200, session=SESSION_B)
        self.assertEqual(self.spans(), [(0, 100, 1, BRANCH, SESSION_A), (30, 200, 1, BRANCH, SESSION_B)])

    def test_the_folder_names_the_repository_or_itself(self):
        plain = self.base / "notes"
        plain.mkdir()
        self.ev("UserPromptSubmit", 0, cwd=str(plain))
        self.ev("Stop", 10, cwd=str(plain))
        row = self.conn.execute("SELECT repo_path, project, branch FROM kiply_agent_spans").fetchone()
        self.assertEqual(tuple(row), (None, "notes", None))
        # a linked worktree is named after its repository
        wt = self.base / "wt" / "atlas-export"
        (wt).mkdir(parents=True)
        gitdir = self.repo / ".git" / "worktrees" / "atlas-export"
        gitdir.mkdir(parents=True)
        (gitdir / "HEAD").write_text(f"ref: refs/heads/{BRANCH}\n")
        (gitdir / "commondir").write_text("../..\n")
        (wt / ".git").write_text(f"gitdir: {gitdir}\n")
        gitinfo.reset_caches()
        self.ev("UserPromptSubmit", 100, cwd=str(wt), session=SESSION_B)
        row = self.conn.execute("SELECT repo_path, project, branch FROM kiply_agent_spans WHERE session = ?", (SESSION_B,)).fetchone()
        self.assertEqual(tuple(row), (os.path.realpath(wt), "atlas", BRANCH))

    def test_reading_clips_to_the_day_and_draws_a_live_span_up_to_now(self):
        self.ev("UserPromptSubmit", 0)
        self.ev("PostToolUse", 120)
        rows = AS.day_rows(self.conn, THU, now=self.t0 + 300)
        self.assertEqual([(r["start"] - self.t0, r["end"] - self.t0, r["live"]) for r in rows], [(0, 300, True)])
        stale = AS.day_rows(self.conn, THU, now=self.t0 + 120 + AS.LIVE_S + 1)
        self.assertEqual([(r["end"] - self.t0, r["live"]) for r in stale], [(120, False)])
        self.assertEqual((rows[0]["project"], rows[0]["branch"], rows[0]["cwd"]), ("atlas", BRANCH, self.cwd))
        self.assertEqual(AS.day_rows(self.conn, timeutil.add_days(THU, 1), now=self.t0 + 300), [])
        midnight = timeutil.day_bounds(THU)[1]
        AS.record(self.conn, agent="claude-code", session=SESSION_B, event="UserPromptSubmit", cwd=self.cwd, ts=midnight - 600)
        AS.record(self.conn, agent="claude-code", session=SESSION_B, event="Stop", cwd=self.cwd, ts=midnight + 600)
        late = [r for r in AS.day_rows(self.conn, THU, now=midnight + 7200) if r["session"] == SESSION_B[:8]]
        self.assertEqual([(r["start"], r["end"]) for r in late], [(midnight - 600, midnight)])

    def test_only_an_entry_that_names_claude_turns_it_off(self):
        def cfg(*apps):
            return {"tracking": {"ignore_apps": list(apps)}}

        for entry in ("claude", "Claude Code", "claude-code", "CLAUDE_CODE", " claudecode "):
            self.assertTrue(AS.ignored(cfg("bitwarden", entry)), entry)
        for entry in ("code", "c", "de", "laude", "claude-desktop", "", 5, None):
            self.assertFalse(AS.ignored(cfg(entry)), entry)
        self.assertFalse(AS.ignored({}))

    def test_folders_must_be_plain_absolute_paths(self):
        self.assertEqual(AS.clean_cwd("/home/me/projects/atlas/../atlas/"), "/home/me/projects/atlas")
        for bad in ("relative", "", "/a\tb", "/a\u202eb", "/a\u2066b", "/a\u2029b", "/a\x85b", "/" + "x" * 1024, b"/x", None):
            self.assertIsNone(AS.clean_cwd(bad), repr(bad))

    def test_a_database_that_never_had_an_event_reads_as_empty(self):
        self.assertEqual(AS.day_rows(self.conn, THU), [])
        self.assertEqual(AS.spans_between(self.conn, 0, 1e10), [])


# =========================================================================== ingest, lane, totals


class IngestTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)
        self.repo = make_repo(self.h.root / "repos")
        self.cwd = str(self.repo)

    def body(self, event: str, dt: float = 0, **over) -> dict:
        out = {"v": 1, "ts": self.h.clock() + dt, "agent": "claude-code", "event": event, "cwd": self.cwd, "session": SESSION_A}
        out.update(over)
        return out

    def send(self, event: str, **kw):
        return self.h.post("/api/ingest/agent", self.body(event, **kw), token="ingest")

    def rows(self) -> list:
        return self.h.db().execute("SELECT session, branch, closed FROM kiply_agent_spans ORDER BY id").fetchall()

    def test_the_route_takes_only_the_ingest_token(self):
        for kw in ({"token": None}, {"token": "ui"}, {"token": ("ingest", "0" * 64)}):
            r = self.h.post("/api/ingest/agent", self.body("UserPromptSubmit"), **kw)
            self.assertEqual(r.status, 401, kw)
        self.assertEqual(self.h.db().execute("SELECT name FROM sqlite_master WHERE name = 'kiply_agent_spans'").fetchall(), [])

    def test_payloads_that_can_never_be_accepted_are_400_and_large_ones_413(self):
        for over in ({"event": "PreToolUse"}, {"event": None}, {"agent": "other-agent"}, {"session": SID},
                     {"session": "ABCDEF0123456789"}, {"session": "ab" * 40}, {"cwd": "relative/dir"}, {"cwd": "/a\x00b"},
                     {"cwd": "/x/ y"}, {"cwd": "/" + "x" * 2000}, {"cwd": 7}, {"ts": "now"}):
            r = self.h.post("/api/ingest/agent", dict(self.body("Stop"), **over), token="ingest")
            self.assertEqual(r.status, 400, over)
            self.assertEqual(r.error_code, "bad_payload", over)
        self.assertEqual(self.send("Stop", dt=-3600).error_code, "bad_ts")
        r = self.h.post("/api/ingest/agent", dict(self.body("Stop"), pad="x" * 20000), token="ingest")
        self.assertEqual(r.status, 413)
        self.assertEqual(self.h.db().execute("SELECT COUNT(*) FROM sqlite_master WHERE name = 'kiply_agent_spans'").fetchone()[0], 0)

    def test_events_become_one_working_span_on_the_day_lane(self):
        self.assertEqual(self.send("UserPromptSubmit", dt=-500).json["stored"], True)
        self.send("PostToolUse", dt=-300)
        r = self.send("Stop", dt=-200, extra_field="ignored")
        self.assertEqual(r.status, 200)
        self.assertEqual(set(r.json), {"ok", "server_ts", "paused_until", "stored"})
        self.assertEqual([tuple(x) for x in self.rows()], [(SESSION_A, BRANCH, 1)])
        lane = self.h.get(f"/api/day?date={THU}").json["agent_sessions"]
        self.assertEqual([(a["project"], a["branch"], round(a["seconds"])) for a in lane], [("atlas", BRANCH, 300)])
        self.assertEqual(lane[0]["agent"], "claude-code")

    def test_nothing_is_stored_while_paused_and_an_open_span_ends_at_its_last_event(self):
        self.send("UserPromptSubmit", dt=-500)
        self.send("PostToolUse", dt=-400)
        self.assertEqual(self.h.post("/api/pause", {"minutes": 30}).status, 200)
        r = self.send("PostToolUse", dt=-100)
        self.assertEqual((r.status, r.json["stored"]), (200, False))
        self.assertIsNotNone(r.json["paused_until"])
        row = self.h.db().execute("SELECT end_ts - start_ts, closed FROM kiply_agent_spans").fetchone()
        self.assertEqual((round(row[0]), row[1]), (100, 1))

    def test_ignore_apps_naming_claude_turns_it_off(self):
        config.update({"tracking": {"ignore_apps": ["bitwarden", "Claude"]}})
        r = self.send("UserPromptSubmit")
        self.assertEqual((r.status, r.json["stored"]), (200, False))
        self.assertEqual(self.h.db().execute("SELECT COUNT(*) FROM sqlite_master WHERE name = 'kiply_agent_spans'").fetchone()[0], 0)

    def test_the_lane_adds_no_time_to_any_total_and_is_neither_assignable_nor_pushable(self):
        start = at(THU, 9, 0)
        self.h.add_segment(start, start + 3600, project="(none)")
        self.h.add_segment(start + 3600, start + 5400, app="chrome", facets={"domain": "github.com"})
        before_day = self.h.get(f"/api/day?date={THU}").json
        before_days = self.h.get(f"/api/days?from={THU}&to={THU}").json
        before_tree = self.h.get(f"/api/activities?from={THU}&to={THU}").json
        AS.record(self.h.db(), agent="claude-code", session=SESSION_A, event="UserPromptSubmit", cwd=self.cwd, ts=start + 600)
        for dt in (1800, 3000):
            AS.record(self.h.db(), agent="claude-code", session=SESSION_A, event="PostToolUse", cwd=self.cwd, ts=start + dt)
        AS.record(self.h.db(), agent="claude-code", session=SESSION_A, event="Stop", cwd=self.cwd, ts=start + 4200)
        AS.record(self.h.db(), agent="claude-code", session=SESSION_B, event="UserPromptSubmit", cwd=self.cwd, ts=start + 7200)
        AS.record(self.h.db(), agent="claude-code", session=SESSION_B, event="Stop", cwd=self.cwd, ts=start + 9000)  # nothing on screen
        after_day = self.h.get(f"/api/day?date={THU}").json
        self.assertEqual(len(after_day["agent_sessions"]), 2)
        for key in ("totals", "by_wp", "by_app", "slices", "meetings", "first_ts", "last_ts"):
            self.assertEqual(after_day[key], before_day[key], key)
        self.assertNotIn("claude-code", json.dumps(after_day["by_app"]))
        self.assertEqual(self.h.get(f"/api/days?from={THU}&to={THU}").json, before_days)
        self.assertEqual(self.h.get(f"/api/activities?from={THU}&to={THU}").json, before_tree)

    def test_the_setup_route_only_reads_claude_code_settings(self):
        claude = Path(os.environ["HOME"]) / ".claude"
        claude.mkdir()
        settings = claude / "settings.json"
        settings.write_text('{"model": "opus", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "notify-send done"}]}]}}')
        before = settings.read_bytes()
        info = self.h.get("/api/integrations/claude-code").json
        self.assertEqual(settings.read_bytes(), before, "the daemon never writes ~/.claude")
        self.assertEqual(sorted(p.name for p in claude.iterdir()), ["settings.json"], "no backup, no temporary file")
        self.assertEqual((info["installed"], info["can_apply"], info["can_uninstall"]), (False, True, False))
        self.assertEqual(info["settings_path"], "~/.claude/settings.json")
        self.assertTrue(info["install_command"].endswith(" hook install"))
        self.assertTrue(info["uninstall_command"].endswith(" hook uninstall"))
        self.assertIn("UserPromptSubmit", info["diff_preview"])
        self.assertNotIn("notify-send", info["diff_preview"])
        self.assertFalse(any(k.startswith("_") for k in info))
        self.assertIn(self.h.post("/api/integrations/claude-code", {"confirm": True}).status, (404, 405))
        self.send("SessionStart")
        self.assertEqual(self.h.get("/api/integrations/claude-code").json["last_event_age_s"], 0)


# =========================================================================== suggestions


class SuggestTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = db.connect(os.path.join(tmp.name, "t.db"))
        self.addCleanup(self.conn.close)
        self.cfg = config.deep_merge(config.DEFAULTS, TS.OP_CFG)
        patcher = mock.patch.object(enrich_hints, "_known", frozenset(TS.KNOWN))  # the known projects
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(calendar_ics, "calendar_events", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.op = TS.FakeOp(TS.WP17, TS.WP18)

    def span(self, start_min: float, dur_min: float, *, branch: str | None = BRANCH, repo: str = "/home/me/projects/atlas",
             session: str = SESSION_A) -> None:
        AS.ensure_schema(self.conn)
        s = TS.T + start_min * 60
        self.conn.execute("INSERT INTO kiply_agent_spans(day,agent,session,cwd,repo_path,project,branch,start_ts,end_ts,closed)"
                          " VALUES(?,?,?,?,?,?,?,?,?,1)", (TS.DAY, "claude-code", session, repo, repo, repo.rsplit("/", 1)[-1],
                                                          branch, s, s + dur_min * 60))

    def run_(self, slices):
        return suggest.suggestions(self.conn, self.cfg, TS.DAY, TS.DAY, self.op, now=TS.NOW, timeline=lambda *a: slices)

    def by_ctx(self, out, ctx):
        return next(s for s in out if s.get("ctx_key") == ctx)

    def test_none_time_while_claude_worked_suggests_the_package_its_branch_names(self):
        none = TS.sl(0, 30, project="(none)", ctx="vscode|project=(none)")
        self.span(5, 20)
        item = self.by_ctx(self.run_([none]), "vscode|project=(none)")
        top = item["candidates"][0]
        self.assertEqual(top["wp_id"], 4217)
        self.assertIn("Claude Code worked in atlas (task/apex-17-export)", top["reasons"])
        self.assertLess(top["score"], suggest.STRONG_SCORE, "informative evidence is never strong on its own")
        self.assertFalse(item["strong"])
        self.assertEqual([(e["project"], e["branch"], e["seconds"]) for e in item["agent_sessions"]], [("atlas", BRANCH, 1200)])
        self.assertEqual(none["assignment"], None, "nothing is assigned")

    def test_other_unassigned_time_gets_it_too_but_not_another_repository_or_a_meeting(self):
        self.span(0, 60)
        web = TS.sl(0, 20, app="chrome", domain="docs.acme.example")
        harbor = TS.sl(20, 20, project="harbor", repo_path="/home/me/projects/harbor", ctx="vscode|project=harbor")
        meeting = TS.sl(40, 20, app="meeting", track="meeting", meeting="Weekly sync")
        out = self.run_([web, harbor, meeting])
        self.assertEqual(self.by_ctx(out, web["ctx_key"])["candidates"][0]["wp_id"], 4217)
        for ctx in (harbor["ctx_key"], meeting["ctx_key"]):
            item = self.by_ctx(out, ctx)
            self.assertNotIn("agent_sessions", item)
            self.assertFalse(any("Claude Code" in r for c in item["candidates"] for r in c["reasons"]))

    def test_a_branch_without_a_key_is_listed_as_evidence_without_a_candidate(self):
        self.span(0, 30, branch="main")
        item = self.by_ctx(self.run_([TS.sl(0, 30, project="(none)", ctx="vscode|project=(none)")]), "vscode|project=(none)")
        self.assertEqual(item["candidates"], [])
        self.assertEqual(item["agent_sessions"][0]["branch"], "main")

    def test_ignoring_claude_drops_the_evidence(self):
        self.span(0, 30)
        self.cfg = config.deep_merge(self.cfg, {"tracking": {"ignore_apps": ["claude-code"]}})
        item = self.by_ctx(self.run_([TS.sl(0, 30, project="(none)", ctx="vscode|project=(none)")]), "vscode|project=(none)")
        self.assertNotIn("agent_sessions", item)
        self.assertEqual(item["candidates"], [])


# =========================================================================== ~/.claude/settings.json


class _Settings(unittest.TestCase):
    """A temporary HOME with an empty ``~/.claude``; ``CLAUDE_CONFIG_DIR`` unset. No tests of its own."""

    LAUNCHER = "/home/me/.local/bin/kiply"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.claude = self.home / ".claude"
        self.claude.mkdir(parents=True)
        self.path = self.claude / "settings.json"
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)

    USER = {
        "env": {"ACME_TOKEN": "user-secret-value"},
        "hooks": {
            "PostToolUse": [{"matcher": "Edit|Write", "hooks": [{"type": "command", "command": "ruff format"}]}],
            "Stop": [{"hooks": [{"type": "command", "command": "notify-send 'Claude is done'"}]}],
            "Notification": [{"hooks": [{"type": "command", "command": "paplay bell.oga"}]}],
        },
        "model": "opus",
    }

    def write(self, data, mode: int = 0o644) -> None:
        self.path.write_text(json.dumps(data, indent=2) + "\n")
        os.chmod(self.path, mode)

    def read(self) -> dict:
        return json.loads(self.path.read_text())

    def apply(self, action: str = "install", launcher: str | None = None) -> dict:
        return CC.apply(action, launcher=launcher or self.LAUNCHER)


class SetupTest(_Settings):
    def test_install_merges_after_the_users_hooks_and_keeps_everything_else(self):
        self.write(self.USER, 0o640)
        res = self.apply()
        self.assertTrue(res["applied"], res)
        data = self.read()
        self.assertEqual(data["env"], self.USER["env"])
        self.assertEqual(data["model"], "opus")
        self.assertEqual(list(data), ["env", "hooks", "model"])
        hooks = data["hooks"]
        self.assertEqual(list(hooks)[:3], ["PostToolUse", "Stop", "Notification"], "the user's events first, in their order")
        for event in ("PostToolUse", "Stop", "Notification"):
            self.assertEqual(hooks[event][0], self.USER["hooks"][event][0], f"{event}: the user's group untouched and first")
        self.assertEqual(hooks["Notification"], self.USER["hooks"]["Notification"])
        for event in CC.HOOK_EVENTS:
            ours = [h for g in hooks[event] for h in g["hooks"] if CC.is_ours(h)]
            self.assertEqual(ours, [CC.desired_hook(event, f"{self.LAUNCHER} hook")], event)
            self.assertEqual(hooks[event][-1]["hooks"], ours, "our entry is a group of its own, at the end")
        self.assertIs(hooks["PostToolUse"][-1]["hooks"][0]["async"], True)
        self.assertEqual(hooks["PostToolUse"][-1]["matcher"], "*")
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o640, "the file mode is kept")
        backup = Path(res["backup"])
        self.assertEqual(json.loads(backup.read_text()), self.USER)
        self.assertEqual(sorted(p.name for p in self.claude.iterdir() if p.name.endswith(".tmp")), [])

    def test_install_is_idempotent_and_updates_a_stale_entry_in_place(self):
        self.write(self.USER)
        self.apply(launcher="/opt/old/bin/kiply")
        once = self.path.read_bytes()
        plan = CC.plan("install", launcher="/opt/old/bin/kiply")
        self.assertEqual((plan["installed"], plan["changes"], plan["can_apply"]), (True, False, False))
        res = self.apply(launcher="/opt/old/bin/kiply")
        self.assertFalse(res["applied"])
        self.assertEqual(self.path.read_bytes(), once, "a second install writes nothing")
        stale = CC.plan("install", launcher=self.LAUNCHER)
        self.assertEqual((stale["installed"], stale["partial"]), (False, True))
        self.assertEqual(set(stale["events"].values()), {"stale"})
        self.assertTrue(self.apply()["applied"])
        hooks = self.read()["hooks"]
        for event in CC.HOOK_EVENTS:
            ours = [h["command"] for g in hooks[event] for h in g["hooks"] if CC.is_ours(h)]
            self.assertEqual(ours, [f"{self.LAUNCHER} hook"], "replaced, not added")
        self.assertEqual(len(hooks["Stop"]), 2, "the user's group and ours, no third one")

    def test_install_keeps_one_kiply_entry_per_event(self):
        ours = {"type": "command", "command": f"{self.LAUNCHER} hook", "timeout": 5}
        data = json.loads(json.dumps(self.USER))
        data["hooks"]["Stop"] = [{"hooks": [dict(ours)]}, {"hooks": [{"type": "command", "command": "notify-send x"}, dict(ours)]},
                                 {"hooks": [dict(ours)]}, {"hooks": []}]
        self.write(data)
        self.assertTrue(self.apply()["applied"])
        stop = self.read()["hooks"]["Stop"]
        self.assertEqual(stop, [{"hooks": [CC.desired_hook("Stop", f"{self.LAUNCHER} hook")]},
                                {"hooks": [{"type": "command", "command": "notify-send x"}]}, {"hooks": []}],
                         "the first one kept, the duplicates and the group only they made up gone, the user's empty group kept")

    def test_uninstall_removes_only_kiply_entries(self):
        data = json.loads(json.dumps(self.USER))
        data["hooks"]["Stop"][0]["hooks"].append({"type": "command", "command": f"{self.LAUNCHER} hook", "timeout": 5})
        data["hooks"]["SessionStart"] = [{"hooks": []}]  # the user's own empty group stays
        self.write(data)
        self.assertTrue(self.apply()["applied"])
        self.assertTrue(self.apply("uninstall")["applied"])
        after = self.read()
        expected = json.loads(json.dumps(self.USER))
        expected["hooks"]["SessionStart"] = [{"hooks": []}]
        self.assertEqual(after, expected)
        self.assertEqual(list(after["hooks"]), ["PostToolUse", "Stop", "Notification", "SessionStart"])
        self.assertFalse(self.apply("uninstall")["applied"], "nothing left to remove")
        # a file that only ever had ours loses the hooks object too
        self.write({"model": "opus"})
        self.apply()
        self.apply("uninstall")
        self.assertEqual(self.read(), {"model": "opus"})

    def test_a_new_file_is_private_and_a_symlinked_one_stays_a_symlink(self):
        self.assertTrue(self.apply()["applied"])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertTrue(CC.plan("install", launcher=self.LAUNCHER)["installed"])
        dotfiles = self.home / "dotfiles"
        dotfiles.mkdir()
        target = dotfiles / "claude-settings.json"
        target.write_text(json.dumps(self.USER))
        self.path.unlink()
        self.path.symlink_to(target)
        self.assertTrue(self.apply()["applied"])
        self.assertTrue(self.path.is_symlink())
        self.assertTrue(CC.plan("install", launcher=self.LAUNCHER)["installed"])

    def test_files_it_cannot_understand_are_left_untouched(self):
        for text in ("{not json", "[1, 2]", '{"hooks": []}', '{"hooks": {"Stop": {"hooks": []}}}', '{"hooks": {"Stop": [3]}}'):
            self.path.write_text(text)
            res = self.apply()
            self.assertFalse(res["applied"], text)
            self.assertIn("left untouched", res["reason"])
            self.assertEqual(self.path.read_text(), text)

    def test_no_claude_directory_is_refused(self):
        self.path.unlink(missing_ok=True)
        self.claude.rmdir()
        res = self.apply()
        self.assertFalse(res["applied"])
        self.assertIn("is Claude Code installed", res["reason"])
        self.assertFalse(self.claude.exists())

    def test_claude_config_dir_is_honoured(self):
        other = self.home / "alt-claude"
        other.mkdir()
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(other)}):
            self.assertTrue(self.apply()["applied"])
        self.assertTrue((other / "settings.json").exists())
        self.assertFalse(self.path.exists())

    def test_the_preview_shows_only_the_hooks_change(self):
        self.write(self.USER)
        plan = CC.plan("install", launcher=self.LAUNCHER)
        diff = plan["diff_preview"]
        self.assertIn(f'"command": "{self.LAUNCHER} hook"', diff)
        for secret in ("user-secret-value", "ACME_TOKEN", "ruff format", "notify-send", "opus"):
            self.assertNotIn(secret, diff)
        self.assertFalse(plan["reformats"])
        self.path.write_text(json.dumps(self.USER))  # one line: writing it re-indents the file, and the plan says so
        self.assertTrue(CC.plan("install", launcher=self.LAUNCHER)["reformats"])

    def test_a_file_changed_after_the_preview_is_not_overwritten(self):
        self.write(self.USER)
        real_plan = CC.plan

        def plan_then_edit(*a, **kw):
            p = real_plan(*a, **kw)
            self.path.write_text(json.dumps({"model": "changed meanwhile"}))
            return p

        with mock.patch.object(CC, "plan", plan_then_edit):
            res = self.apply()
        self.assertFalse(res["applied"])
        self.assertEqual(self.read(), {"model": "changed meanwhile"})


class CliTest(_Settings):
    """``kiply hook install`` / ``uninstall`` and the doctor check, with a temporary HOME and a fake launcher on the PATH."""

    def setUp(self):
        super().setUp()
        bin_dir = self.home / ".local" / "bin"
        bin_dir.mkdir(parents=True)
        launcher = bin_dir / "kiply"
        launcher.write_text("#!/bin/sh\nexit 0\n")
        launcher.chmod(0o755)
        patcher = mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:/usr/bin:/bin"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.launcher = str(launcher)

    def cli(self, *argv, interactive: bool = False, answer: str = "y") -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "_is_interactive", return_value=interactive), mock.patch.object(cli, "_ask", return_value=answer), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_install_shows_the_change_and_needs_a_confirmation(self):
        self.write(self.USER)
        before = self.path.read_bytes()
        rc, out, err = self.cli("hook", "install")
        self.assertEqual(rc, 2)
        self.assertIn("--yes", err)
        self.assertEqual(self.path.read_bytes(), before)
        rc, out, _ = self.cli("hook", "install", interactive=True, answer="n")
        self.assertEqual(rc, 1)
        self.assertIn(f"{self.launcher} hook", out, "the change is shown before the question")
        self.assertEqual(self.path.read_bytes(), before)
        rc, out, _ = self.cli("hook", "install", interactive=True, answer="y")
        self.assertEqual(rc, 0)
        self.assertIn("Claude Code hooks installed", out)
        self.assertTrue(CC.plan("install")["installed"])
        rc, out, _ = self.cli("hook", "install", "--yes")
        self.assertEqual(rc, 0)
        self.assertIn("Nothing to do", out)
        rc, out, _ = self.cli("hook", "uninstall", "--yes")
        self.assertEqual(rc, 0)
        self.assertEqual(self.read(), self.USER)
        rc, out, _ = self.cli("hook", "uninstall", "--yes")
        self.assertEqual((rc, "Nothing to do" in out), (0, True))

    def test_a_file_edited_while_the_question_waits_is_not_written(self):
        self.write(self.USER)
        edited = json.dumps({"model": "edited while asked"})

        def answer_after_an_edit(_prompt):
            self.path.write_text(edited)
            return "y"

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "_is_interactive", return_value=True), mock.patch.object(cli, "_ask", answer_after_an_edit), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["hook", "install"])
        self.assertEqual(rc, 1)
        self.assertIn("changed after it was shown", err.getvalue())
        self.assertEqual(self.path.read_text(), edited)
        self.assertEqual([p.name for p in self.claude.iterdir()], ["settings.json"], "no backup either")

    def test_install_reports_what_it_cannot_do(self):
        self.path.write_text("{broken")
        rc, _out, err = self.cli("hook", "install", "--yes")
        self.assertEqual(rc, 1)
        self.assertIn("left untouched", err)
        self.assertEqual(self.path.read_text(), "{broken")

    def doctor(self) -> dict:
        checks = []
        cli._claude_code_check(lambda i, s, d="", a=None: checks.append({"id": i, "state": s, "detail": d, "action": a}))
        self.assertEqual(len(checks), 1)
        return checks[0]

    def test_doctor_says_whether_the_hooks_are_installed(self):
        c = self.doctor()
        self.assertEqual((c["id"], c["state"], c["action"]), ("claude_code", "optional", "kiply hook install"))
        self.cli("hook", "install", "--yes")
        self.assertEqual(self.doctor()["state"], "ok")
        data = self.read()
        del data["hooks"]["Stop"]
        self.write(data)
        c = self.doctor()
        self.assertEqual((c["state"], c["action"]), ("todo", "kiply hook install"))
        self.path.unlink()
        self.claude.rmdir()
        c = self.doctor()
        self.assertEqual(c["state"], "optional")
        self.assertIn("Claude Code installed", c["detail"])

    def test_doctor_runs_the_check(self):
        with mock.patch.object(cli, "_claude_code_check") as check, mock.patch.object(cli, "_run", return_value=(None, "")), \
                mock.patch.object(cli, "_gnome_check"), mock.patch.object(cli, "_tools_check"), \
                mock.patch.dict(os.environ, {"KIPLY_CONFIG_DIR": str(self.home / "cfg"), "KIPLY_PORT": str(_free_port())}):
            cli.run_doctor(skip_op_test=True)
        check.assert_called_once()


if __name__ == "__main__":
    unittest.main()
