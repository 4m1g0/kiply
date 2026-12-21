"""Tests of the meeting-evidence probes and the ``SignalPoller`` (SPEC 12.3).

Nothing here runs ``pactl`` or reads the real ``/proc`` or ``/sys``: the probes take their roots and runners as
parameters, so every test builds a fake tree in a temporary directory (symlinks only; no device node is ever opened).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from kiply import config, signals  # noqa: E402

SECRET = "SECRET-APP-NAME-77"


def stream(app: str = "Google Chrome", binary: str = "chrome", pid: str | int = "4711", *, corked: bool = False,
           media: str = "Playback", **props) -> dict:
    p = {"application.name": app, "application.process.binary": binary, "application.process.id": str(pid),
         "media.name": media}
    p.update(props)
    return {"index": 1, "corked": corked, "properties": p}


class FakePactl:
    """Callable standing in for ``signals.pactl_json``; answers from a dict keyed by the pactl arguments."""

    def __init__(self, answers: dict[tuple, list | None]) -> None:
        self.answers = answers
        self.calls: list[tuple] = []

    def __call__(self, *args: str):
        self.calls.append(args)
        return self.answers.get(args)


class TmpCase(unittest.TestCase):
    def tmp(self) -> Path:
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        return Path(os.path.realpath(d.name))


# ---------------------------------------------------------------------------------------------------- pactl_json


class PactlJsonTest(unittest.TestCase):
    @staticmethod
    def runner(rc=0, out=b"[]", exc: Exception | None = None):
        seen = []

        def run(cmd, **kw):
            seen.append((cmd, kw))
            if exc is not None:
                raise exc
            return SimpleNamespace(returncode=rc, stdout=out)

        run.seen = seen
        return run

    def test_parses_a_json_list(self):
        run = self.runner(out=json.dumps([{"a": 1}]).encode())
        self.assertEqual(signals.pactl_json("list", "sources", runner=run), [{"a": 1}])

    def test_command_is_an_argument_list_with_json_output_and_the_c_locale(self):
        run = self.runner()
        signals.pactl_json("list", "sink-inputs", runner=run)
        cmd, kw = run.seen[0]
        self.assertEqual(cmd, ["pactl", "-f", "json", "list", "sink-inputs"])
        self.assertEqual(kw["env"]["LC_ALL"], "C")
        self.assertNotIn("shell", kw)
        self.assertEqual(kw["timeout"], 2.0)
        self.assertTrue(kw["capture_output"])

    def test_every_failure_mode_is_none_meaning_unknown(self):
        cases = [self.runner(rc=1), self.runner(out=b"not json"), self.runner(out=b'{"a": 1}'), self.runner(out=b"null"),
                 self.runner(exc=FileNotFoundError("pactl")), self.runner(exc=subprocess.TimeoutExpired("pactl", 2)),
                 self.runner(exc=OSError("boom")), self.runner(out=b"\xff\xfe")]
        for run in cases:
            self.assertIsNone(signals.pactl_json("list", "sources", runner=run))

    def test_an_empty_list_is_not_unknown(self):
        self.assertEqual(signals.pactl_json("list", "source-outputs", runner=self.runner(out=b"[]")), [])


# -------------------------------------------------------------------------------------------------- audio_streams


class AudioStreamsTest(unittest.TestCase):
    SO = ("list", "source-outputs")
    SI = ("list", "sink-inputs")
    SRC = ("list", "sources")

    def test_active_microphone_and_playback_streams(self):
        p = FakePactl({self.SO: [stream("Google Chrome input", "chrome", 10)], self.SI: [stream("Google Chrome", "chrome", 10)],
                       self.SRC: [{"index": 5, "name": "alsa_input.mic", "properties": {"device.class": "sound"}}]})
        out = signals.audio_streams(p)
        self.assertEqual(out["mic"], [{"name": "Google Chrome input", "binary": "chrome", "pid": 10}])
        self.assertEqual(out["playback"], [{"name": "Google Chrome", "binary": "chrome", "pid": 10}])

    def test_corked_streams_do_not_count(self):
        p = FakePactl({self.SO: [stream(corked=True)], self.SI: [stream(corked=True)], self.SRC: []})
        self.assertEqual(signals.audio_streams(p), {"mic": [], "playback": []})

    def test_ignored_apps_and_media_names_do_not_count(self):
        so = [stream("pavucontrol", "pavucontrol"), stream("Whatever", "x", media="Peak detect"),
              stream("Volume Meter app", "y", media="Volume Meter"), stream("Zoom", "zoom", 7)]
        p = FakePactl({self.SO: so, self.SI: [stream("EasyEffects", "easyeffects")], self.SRC: []})
        out = signals.audio_streams(p)
        self.assertEqual([m["binary"] for m in out["mic"]], ["zoom"])
        self.assertEqual(out["playback"], [])

    def test_monitor_captures_are_not_a_microphone(self):
        so = [dict(stream("Recorder", "obs"), source=3), dict(stream("Recorder2", "obs2"), source=4),
              stream("Hint", "hint", **{"stream.capture.sink": "true"}), dict(stream("Real", "zoom"), source=9)]
        sources = [{"index": 3, "name": "alsa_output.x.monitor", "properties": {}},
                   {"index": 4, "name": "other", "properties": {"device.class": "monitor"}},
                   {"index": 9, "name": "alsa_input.mic", "properties": {"device.class": "sound"}}]
        p = FakePactl({self.SO: so, self.SI: [], self.SRC: sources})
        self.assertEqual([m["binary"] for m in signals.audio_streams(p)["mic"]], ["zoom"])

    def test_the_sources_call_is_skipped_when_there_are_no_capture_streams(self):
        p = FakePactl({self.SO: [], self.SI: []})
        signals.audio_streams(p)
        self.assertNotIn(self.SRC, p.calls)

    def test_a_failing_call_leaves_the_other_result_intact(self):
        p = FakePactl({self.SO: None, self.SI: [stream("Zoom", "zoom")]})
        out = signals.audio_streams(p)
        self.assertIsNone(out["mic"])
        self.assertEqual(len(out["playback"]), 1)
        p = FakePactl({self.SO: [stream("Zoom", "zoom")], self.SI: None, self.SRC: []})
        out = signals.audio_streams(p)
        self.assertIsNone(out["playback"])
        self.assertEqual(len(out["mic"]), 1)

    def test_everything_failing_is_unknown_for_both(self):
        self.assertEqual(signals.audio_streams(FakePactl({})), {"mic": None, "playback": None})

    def test_a_failing_sources_call_does_not_lose_the_microphone(self):
        p = FakePactl({self.SO: [stream("Zoom", "zoom")], self.SI: [], self.SRC: None})
        self.assertEqual(len(signals.audio_streams(p)["mic"]), 1)

    def test_hostile_or_broken_output_is_tolerated_and_bounded(self):
        junk = ["x", None, 5, [], {"properties": "no"}, {"properties": None}, {"corked": False}]
        many = [stream(f"App{i}", f"app{i}", i) for i in range(1000)]
        p = FakePactl({self.SO: junk + many, self.SI: junk, self.SRC: junk})
        out = signals.audio_streams(p)
        self.assertLessEqual(len(out["mic"]), 200)
        self.assertEqual(out["playback"], [{"name": "", "binary": "", "pid": None}] * 3)

    def test_binary_is_lower_case_and_pid_must_be_numeric(self):
        so = [stream("Zoom", "Zoom.US", "12"), stream("X", "x", "not-a-number"), stream("Y", "y", True)]
        out = signals.audio_streams(FakePactl({self.SO: so, self.SI: [], self.SRC: []}))
        self.assertEqual([(m["binary"], m["pid"]) for m in out["mic"]], [("zoom.us", 12), ("x", None), ("y", None)])

    def test_application_name_is_the_fallback_identity_and_names_are_bounded(self):
        so = [stream("A" * 500, "")]
        out = signals.audio_streams(FakePactl({self.SO: so, self.SI: [], self.SRC: []}))
        self.assertEqual(len(out["mic"][0]["name"]), 80)
        self.assertEqual(out["mic"][0]["binary"], "a" * 80)


# ------------------------------------------------------------------------------------------------ camera probes


def make_camera(root: Path, name: str = "video0", *, mm: str = "81:0", caps: str | None = ":capture:",
                index: str | None = "0", usb: str | None = "1-1", control: str = "auto", status: str = "active") -> None:
    """A fake sysfs/udev tree for one video node (symlinks and small files only)."""
    sys_root, udev = root / "sys", root / "udev"
    node = sys_root / "class" / "video4linux" / name
    node.mkdir(parents=True, exist_ok=True)
    (node / "dev").write_text(mm + "\n")
    if index is not None:
        (node / "index").write_text(index + "\n")
    udev.mkdir(exist_ok=True)
    if caps is not None:
        (udev / ("c" + mm)).write_text(f"S:v4l/by-id/x\nE:ID_V4L_CAPABILITIES={caps}\nE:OTHER=1\n")
    if usb is not None:
        dev = sys_root / "devices" / "pci0" / "usb1" / usb
        (dev / "power").mkdir(parents=True, exist_ok=True)
        (dev / "idVendor").write_text("046d\n")
        (dev / "power" / "control").write_text(control + "\n")
        (dev / "power" / "runtime_status").write_text(status + "\n")
        iface = dev / f"{usb}:1.0"
        iface.mkdir(exist_ok=True)
        os.symlink(iface, node / "device")


class CaptureNodesTest(TmpCase):
    def test_udev_capabilities_pick_the_real_capture_node(self):
        root = self.tmp()
        make_camera(root, "video0", mm="81:0", caps=":capture:")
        make_camera(root, "video1", mm="81:1", caps=":", usb=None)  # a UVC metadata node
        self.assertEqual(signals.capture_video_nodes(str(root / "sys"), str(root / "udev")), ["/dev/video0"])

    def test_sysfs_index_is_the_fallback_without_a_udev_record(self):
        root = self.tmp()
        make_camera(root, "video0", caps=None, index="0")
        make_camera(root, "video1", mm="81:1", caps=None, index="1", usb=None)
        self.assertEqual(signals.capture_video_nodes(str(root / "sys"), str(root / "udev")), ["/dev/video0"])

    def test_no_video4linux_directory_means_no_nodes(self):
        root = self.tmp()
        self.assertEqual(signals.capture_video_nodes(str(root / "sys"), str(root / "udev")), [])

    def test_unreadable_node_is_skipped_and_other_entries_are_ignored(self):
        root = self.tmp()
        make_camera(root, "video0")
        (root / "sys" / "class" / "video4linux" / "notvideo").mkdir()
        bad = root / "sys" / "class" / "video4linux" / "video7"
        bad.mkdir()
        self.assertEqual(signals.capture_video_nodes(str(root / "sys"), str(root / "udev")), ["/dev/video0"])


class CameraStreamingTest(TmpCase):
    def test_runtime_pm_active_means_streaming(self):
        root = self.tmp()
        make_camera(root, status="active")
        self.assertEqual(signals.camera_streaming(["/dev/video0"], str(root / "sys")), {"/dev/video0": True})

    def test_runtime_pm_suspended_means_not_streaming(self):
        root = self.tmp()
        make_camera(root, status="suspended")
        self.assertEqual(signals.camera_streaming(["/dev/video0"], str(root / "sys")), {"/dev/video0": False})

    def test_autosuspend_disabled_is_unknown(self):
        root = self.tmp()
        make_camera(root, control="on", status="active")
        self.assertEqual(signals.camera_streaming(["/dev/video0"], str(root / "sys")), {"/dev/video0": None})

    def test_non_usb_camera_is_unknown(self):
        root = self.tmp()
        make_camera(root, usb=None)
        self.assertEqual(signals.camera_streaming(["/dev/video0"], str(root / "sys")), {"/dev/video0": None})

    def test_missing_node_is_unknown(self):
        root = self.tmp()
        self.assertEqual(signals.camera_streaming(["/dev/video9"], str(root / "sys")), {"/dev/video9": None})


class CameraHoldersTest(TmpCase):
    def proc(self, root: Path, pid: int, targets: list[str], comm: str | None = "Chrome\n") -> None:
        fd = root / "proc" / str(pid) / "fd"
        fd.mkdir(parents=True)
        for i, t in enumerate(targets):
            os.symlink(t, fd / str(3 + i))
        if comm is not None:
            (root / "proc" / str(pid) / "comm").write_text(comm)

    def test_finds_the_process_holding_the_node(self):
        root = self.tmp()
        self.proc(root, 123, ["/dev/null", "/dev/video0", "/dev/video0"])
        self.proc(root, 124, ["/dev/null"])
        out = signals.camera_holders(["/dev/video0"], str(root / "proc"), os.getuid())
        self.assertEqual(out, [{"name": "Chrome", "binary": "chrome", "pid": 123}])

    def test_other_users_processes_are_skipped(self):
        root = self.tmp()
        self.proc(root, 123, ["/dev/video0"])
        self.assertEqual(signals.camera_holders(["/dev/video0"], str(root / "proc"), os.getuid() + 1), [])

    def test_non_numeric_entries_and_missing_comm_are_tolerated(self):
        root = self.tmp()
        self.proc(root, 123, ["/dev/video0"], comm=None)
        (root / "proc" / "self").mkdir()
        (root / "proc" / "meminfo").write_text("x")
        out = signals.camera_holders(["/dev/video0"], str(root / "proc"), os.getuid())
        self.assertEqual(out, [{"name": "", "binary": "", "pid": 123}])

    def test_no_nodes_or_no_proc_means_no_holders(self):
        root = self.tmp()
        self.assertEqual(signals.camera_holders([], str(root / "proc")), [])
        self.assertEqual(signals.camera_holders(["/dev/video0"], str(root / "nope")), [])

    def test_a_process_without_a_readable_fd_directory_is_skipped(self):
        root = self.tmp()
        (root / "proc" / "55").mkdir(parents=True)  # no fd directory: hardened or vanished
        self.proc(root, 56, ["/dev/video0"])
        out = signals.camera_holders(["/dev/video0"], str(root / "proc"), os.getuid())
        self.assertEqual([h["pid"] for h in out], [56])

    def test_never_opens_the_device_node(self):
        root = self.tmp()
        self.proc(root, 123, ["/dev/video0"])
        real_open = open
        opened = []

        def spy(path, *a, **k):
            opened.append(str(path))
            return real_open(path, *a, **k)

        with mock.patch("builtins.open", spy):
            signals.camera_holders(["/dev/video0"], str(root / "proc"), os.getuid())
        self.assertFalse([p for p in opened if p.startswith("/dev/")])


class CameraStateTest(TmpCase):
    def state(self, root: Path) -> dict:
        return signals.camera_state(str(root / "sys"), str(root / "udev"), str(root / "proc"), os.getuid())

    def test_no_camera_is_a_definite_not_in_use(self):
        root = self.tmp()
        self.assertEqual(self.state(root), {"active": False, "apps": []})

    def test_a_suspended_usb_camera_skips_the_process_scan(self):
        root = self.tmp()
        make_camera(root, status="suspended")
        with mock.patch.object(signals, "camera_holders", side_effect=AssertionError("scanned /proc")):
            self.assertEqual(self.state(root), {"active": False, "apps": []})

    def test_streaming_camera_with_a_visible_holder(self):
        root = self.tmp()
        make_camera(root, status="active")
        fd = root / "proc" / "77" / "fd"
        fd.mkdir(parents=True)
        os.symlink("/dev/video0", fd / "4")
        (root / "proc" / "77" / "comm").write_text("zoom\n")
        self.assertEqual(self.state(root), {"active": True, "apps": [{"name": "zoom", "binary": "zoom", "pid": 77}]})

    def test_streaming_camera_with_a_sandboxed_holder_is_still_active(self):
        root = self.tmp()
        make_camera(root, status="active")
        (root / "proc").mkdir()
        self.assertEqual(self.state(root), {"active": True, "apps": []})

    def test_unknown_usb_state_without_a_holder_is_not_active(self):
        root = self.tmp()
        make_camera(root, usb=None)
        (root / "proc").mkdir()
        self.assertEqual(self.state(root), {"active": False, "apps": []})

    def test_a_broken_probe_is_unknown_and_logs_only_the_class(self):
        root = self.tmp()
        with mock.patch.object(signals, "capture_video_nodes", side_effect=RuntimeError(SECRET)):
            with self.assertLogs("kiply.signals", level="WARNING") as cm:
                out = self.state(root)
        self.assertEqual(out, {"active": None, "apps": []})
        self.assertIn("RuntimeError", "\n".join(cm.output))
        self.assertNotIn(SECRET, "\n".join(cm.output))


# ----------------------------------------------------------------------------------------------- build_snapshot


class BuildSnapshotTest(unittest.TestCase):
    def test_shape_and_values(self):
        app = {"name": "Zoom", "binary": "zoom", "pid": 5}
        snap = signals.build_snapshot(12.5, {"mic": [app], "playback": []}, {"active": True, "apps": [app]})
        self.assertEqual(snap, {"ts": 12.5, "mic": {"active": True, "apps": [app]}, "camera": {"active": True, "apps": [app]},
                                "speaker": {"active": False, "apps": []}})

    def test_none_means_unknown_for_each_part_independently(self):
        snap = signals.build_snapshot(1.0, {"mic": None, "playback": [{"name": "x", "binary": "x", "pid": 1}]}, None)
        self.assertEqual(snap["mic"], {"active": None, "apps": []})
        self.assertEqual(snap["camera"], {"active": None, "apps": []})
        self.assertIs(snap["speaker"]["active"], True)
        self.assertEqual(signals.build_snapshot(1.0, None, None)["speaker"], {"active": None, "apps": []})

    def test_apps_are_deduplicated_by_binary_and_pid(self):
        a = {"name": "Chrome", "binary": "chrome", "pid": 1}
        snap = signals.build_snapshot(0.0, {"mic": [a, dict(a, name="Chrome again"), dict(a, pid=2)], "playback": []}, None)
        self.assertEqual([x["pid"] for x in snap["mic"]["apps"]], [1, 2])

    def test_snapshot_holds_only_names_binaries_and_pids(self):
        snap = signals.build_snapshot(0.0, {"mic": [{"name": "n", "binary": "b", "pid": 1}], "playback": []}, None)
        self.assertEqual(set(snap), {"ts", "mic", "camera", "speaker"})
        self.assertEqual(set(snap["mic"]["apps"][0]), {"name", "binary", "pid"})

    def test_snapshot_is_json_serialisable(self):
        json.dumps(signals.build_snapshot(0.0, {"mic": [], "playback": []}, {"active": False, "apps": []}))


class ConstantsTest(unittest.TestCase):
    def test_tables_are_lower_case_and_disjoint(self):
        for k in signals.NATIVE_CALL_APPS:
            self.assertEqual(k, k.lower())
        for k in signals.BROWSER_BINARIES | signals.IGNORE_APP_NAMES | signals.IGNORE_MEDIA_NAMES:
            self.assertEqual(k, k.lower())
        self.assertFalse(set(signals.NATIVE_CALL_APPS) & signals.BROWSER_BINARIES)
        self.assertIn("chrome", signals.BROWSER_BINARIES)
        self.assertEqual(signals.NATIVE_CALL_APPS["zoom"], "zoom")


# --------------------------------------------------------------------------------------------------- the poller


def enabled_cfg(on: bool = True) -> dict:
    return config.deep_merge(config.DEFAULTS, {"meetings": {"enabled": on}})


class PollerTest(unittest.TestCase):
    def poller(self, got: list, **kw) -> signals.SignalPoller:
        kw.setdefault("audio", lambda: {"mic": [{"name": "Zoom", "binary": "zoom", "pid": 1}], "playback": []})
        kw.setdefault("camera", lambda: {"active": False, "apps": []})
        kw.setdefault("clock", lambda: 1000.0)
        kw.setdefault("cfg_loader", enabled_cfg)
        return signals.SignalPoller(got.append, **kw)

    def test_poll_once_hands_the_snapshot_to_the_callback_and_returns_it(self):
        got: list = []
        snap = self.poller(got).poll_once()
        self.assertEqual(got, [snap])
        self.assertEqual(snap["ts"], 1000.0)
        self.assertIs(snap["mic"]["active"], True)
        self.assertIs(snap["speaker"]["active"], False)
        self.assertIs(snap["camera"]["active"], False)

    def test_disabled_meetings_poll_nothing(self):
        got: list = []

        def boom():
            raise AssertionError("probe ran")

        p = self.poller(got, cfg_loader=lambda: enabled_cfg(False), audio=boom, camera=boom)
        self.assertIsNone(p.poll_once())
        self.assertEqual(got, [])

    def test_a_broken_config_loader_does_not_stop_detection(self):
        def bad():
            raise RuntimeError("config")

        got: list = []
        self.assertIsNotNone(self.poller(got, cfg_loader=bad).poll_once())
        self.assertEqual(len(got), 1)

    def test_a_failing_audio_probe_makes_audio_unknown_but_keeps_the_camera(self):
        def boom():
            raise RuntimeError(SECRET)

        got: list = []
        with self.assertLogs("kiply.signals", level="WARNING") as cm:
            snap = self.poller(got, audio=boom, camera=lambda: {"active": True, "apps": []}).poll_once()
        self.assertEqual((snap["mic"]["active"], snap["speaker"]["active"], snap["camera"]["active"]), (None, None, True))
        self.assertNotIn(SECRET, "\n".join(cm.output))

    def test_a_failing_camera_probe_makes_the_camera_unknown(self):
        def boom():
            raise RuntimeError(SECRET)

        got: list = []
        with self.assertLogs("kiply.signals", level="WARNING"):
            snap = self.poller(got, camera=boom).poll_once()
        self.assertIsNone(snap["camera"]["active"])
        self.assertIs(snap["mic"]["active"], True)

    def test_a_failing_callback_is_logged_and_never_raised(self):
        def bad(snap):
            raise ValueError(SECRET)

        p = signals.SignalPoller(bad, enabled_cfg, audio=lambda: {"mic": [], "playback": []},
                                 camera=lambda: {"active": False, "apps": []})
        with self.assertLogs("kiply.signals", level="WARNING") as cm:
            self.assertIsNotNone(p.poll_once())
        self.assertNotIn(SECRET, "\n".join(cm.output))

    def test_the_thread_polls_repeatedly_and_stops_promptly(self):
        got: list = []
        three = threading.Event()

        def cb(snap):
            got.append(snap)
            if len(got) >= 3:
                three.set()

        p = signals.SignalPoller(cb, enabled_cfg, interval=0.01, audio=lambda: {"mic": [], "playback": []},
                                 camera=lambda: {"active": False, "apps": []})
        self.assertTrue(p.daemon)
        p.start()
        self.assertTrue(three.wait(3))
        p.stop(2)
        self.assertFalse(p.is_alive())
        n = len(got)
        threading.Event().wait(0.05)
        self.assertEqual(len(got), n)

    def test_stop_before_start_and_twice_is_harmless(self):
        p = self.poller([])
        p.stop(0.1)
        p.stop(0.1)
        self.assertFalse(p.is_alive())

    def test_stop_from_inside_the_callback_does_not_deadlock(self):
        done = threading.Event()
        holder: list = []

        def cb(snap):
            holder[0].stop(1)
            done.set()

        p = signals.SignalPoller(cb, enabled_cfg, interval=0.01, audio=lambda: {"mic": [], "playback": []},
                                 camera=lambda: {"active": False, "apps": []})
        holder.append(p)
        p.start()
        self.assertTrue(done.wait(3))
        p.join(3)
        self.assertFalse(p.is_alive())

    def test_the_loop_survives_an_unexpected_exception(self):
        calls = []
        done = threading.Event()
        p = self.poller([])

        def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("once")
            if len(calls) >= 3:
                done.set()
            return None

        p.poll_once = flaky  # type: ignore[method-assign]
        p._interval = 0.01
        with self.assertLogs("kiply.signals", level="WARNING"):
            p.start()
            self.assertTrue(done.wait(3))
            p.stop(2)
        self.assertFalse(p.is_alive())

    def test_snapshots_flow_into_the_sessionizer_status(self):
        from day_simulator import Rig
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        rig = Rig(tmp.name)
        self.addCleanup(rig.close)
        p = signals.SignalPoller(rig.s.on_signals, enabled_cfg, clock=rig.clock,
                                 audio=lambda: {"mic": [{"name": "Zoom", "binary": "zoom", "pid": 1}],
                                                "playback": [{"name": "Zoom", "binary": "zoom", "pid": 1}]},
                                 camera=lambda: {"active": False, "apps": []})
        p.poll_once()
        st = rig.s.status()
        self.assertEqual(st["mic"], {"active": True, "apps": ["Zoom"]})
        self.assertEqual(st["camera"], {"active": False, "apps": []})


if __name__ == "__main__":
    unittest.main()
