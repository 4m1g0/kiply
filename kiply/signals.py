"""Meeting evidence sources: PipeWire-Pulse streams and V4L2 camera usage (SPEC 12.3).

Everything here is read-only and privacy-preserving: only process names and counts are collected, never audio,
never window text, and never an ``open()`` on ``/dev/video*``. Every function takes the roots it reads from as
parameters so tests can point it at a fake ``/proc`` and ``/sys`` tree.

``SignalPoller`` runs :func:`poll_once` every 5 s in a daemon thread and hands the snapshot to the sessionizer::

    {"ts": float,
     "mic":     {"active": bool | None, "apps": [{"name", "binary", "pid"}]},
     "camera":  {"active": bool | None, "apps": [...]},
     "speaker": {"active": bool | None, "apps": [...]}}

``active: None`` means *unknown* (sound server unreachable, camera state not determinable). The meeting tracker
treats unknown as neutral for a bounded time, so a failed poll can neither end nor extend a meeting.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time
from typing import Any, Callable

from . import config

log = logging.getLogger("kiply.signals")

# Streams that are not a person talking: level meters, volume UIs, loopbacks (lower case). Extend from observed noise.
IGNORE_APP_NAMES = frozenset({"gnome-control-center", "pavucontrol", "pulseaudio volume control", "speech-dispatcher",
                              "easyeffects", "easy effects", "pipewire-media-session", "wireplumber"})
IGNORE_MEDIA_NAMES = frozenset({"peak detect", "volume meter"})
# Executables of conferencing apps that are not browsers: normalised application.process.binary -> provider.
NATIVE_CALL_APPS = {"zoom": "zoom", "zoom.us": "zoom", "teams-for-linux": "teams", "teams": "teams", "slack": "slack",
                    "discord": "discord", "signal-desktop": "signal", "skypeforlinux": "skype", "webex": "webex",
                    "element": "element"}
BROWSER_BINARIES = frozenset({"chrome", "google-chrome", "chromium", "chromium-browser", "brave", "msedge", "firefox",
                              "vivaldi", "opera"})

POLL_INTERVAL_S = 5.0
_SUBPROCESS_TIMEOUT_S = 2.0
_MAX_STREAMS = 200  # a sane bound on what a hostile / broken sound server can make us parse


# ----------------------------------------------------------------------------------------------------- audio


def pactl_json(*args: str, timeout: float = _SUBPROCESS_TIMEOUT_S, runner: Callable[..., Any] | None = None) -> list | None:
    """Run ``pactl -f json <args>`` with ``LC_ALL=C``. Returns the parsed list, or ``None`` when the sound server (or
    the binary) is unreachable. ``None`` means UNKNOWN, never "no call": the caller must not end a meeting on it."""
    run = runner or subprocess.run
    try:
        r = run(["pactl", "-f", "json", *args], capture_output=True, timeout=timeout,
                env=dict(os.environ, LC_ALL="C"), check=False)
        if r.returncode != 0:
            return None
        data = json.loads(r.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return data if isinstance(data, list) else None


def _props(stream: Any) -> dict:
    p = stream.get("properties") if isinstance(stream, dict) else None
    return p if isinstance(p, dict) else {}


def _source_is_monitor(stream: dict, sources_by_index: dict) -> bool:
    if _props(stream).get("stream.capture.sink") == "true":  # PipeWire marks streams that capture a sink monitor
        return True
    src = sources_by_index.get(stream.get("source"))
    if not isinstance(src, dict):
        return False
    return _props(src).get("device.class") == "monitor" or str(src.get("name", "")).endswith(".monitor")


def _app_key(props: dict) -> str:
    binary = str(props.get("application.process.binary") or "").lower()
    return binary or str(props.get("application.name") or "").lower()


def _item(stream: dict) -> dict:
    p = _props(stream)
    pid = p.get("application.process.id")
    pid_n = int(pid) if isinstance(pid, (str, int)) and not isinstance(pid, bool) and str(pid).isdigit() else None
    return {"name": str(p.get("application.name") or "")[:80], "binary": _app_key(p)[:80], "pid": pid_n}


def _stream_ok(stream: Any) -> bool:
    if not isinstance(stream, dict) or stream.get("corked"):  # Chrome keeps an idle corked stream for ~5 s
        return False
    p = _props(stream)
    return (str(p.get("application.name") or "").lower() not in IGNORE_APP_NAMES
            and str(p.get("media.name") or "").lower() not in IGNORE_MEDIA_NAMES)


def audio_streams(pactl: Callable[..., list | None] = pactl_json) -> dict:
    """``{"mic": [...] | None, "playback": [...] | None}`` of uncorked, non-ignored, non-monitor streams.
    Each list is independent: a failing sink-inputs call leaves the mic result intact and vice versa."""
    so = pactl("list", "source-outputs")
    si = pactl("list", "sink-inputs")
    mic: list | None = None
    if so is not None:
        sources: dict = {}
        if so:  # the extra call is only needed to recognise monitors that lack the stream.capture.sink hint
            for s in (pactl("list", "sources") or [])[:_MAX_STREAMS]:
                if isinstance(s, dict) and "index" in s:
                    sources[s["index"]] = s
        mic = [_item(x) for x in so[:_MAX_STREAMS] if _stream_ok(x) and not _source_is_monitor(x, sources)]
    playback = [_item(x) for x in si[:_MAX_STREAMS] if _stream_ok(x)] if si is not None else None
    return {"mic": mic, "playback": playback}


# ---------------------------------------------------------------------------------------------------- camera


def capture_video_nodes(sys_root: str = "/sys", udev_root: str = "/run/udev/data") -> list[str]:
    """``/dev/videoN`` nodes that are real capture devices (UVC exposes extra metadata nodes). udev db first, sysfs
    ``index == 0`` as fallback. Never opens a device node."""
    base = os.path.join(sys_root, "class", "video4linux")
    try:
        names = sorted(n for n in os.listdir(base) if n.startswith("video"))
    except OSError:
        return []
    nodes = []
    for name in names:
        capable = None
        try:
            with open(os.path.join(base, name, "dev")) as f:
                mm = f.read().strip()
            with open(os.path.join(udev_root, "c" + mm)) as f:
                m = re.search(r"^E:ID_V4L_CAPABILITIES=(.*)$", f.read(), re.M)
            capable = bool(m and ":capture:" in m[1])
        except OSError:
            try:
                with open(os.path.join(base, name, "index")) as f:
                    capable = f.read().strip() == "0"
            except OSError:
                pass
        if capable:
            nodes.append("/dev/" + name)
    return nodes


def camera_streaming(nodes: list[str], sys_root: str = "/sys") -> dict[str, bool | None]:
    """USB cameras only: True/False per node from the USB device's runtime-PM state (``active`` = streaming).
    One file read, zero permissions. ``None`` where it cannot be determined (non-USB / MIPI cameras, autosuspend
    disabled so the device is always ``active``)."""
    res: dict[str, bool | None] = {}
    sys_devices = os.path.join(sys_root, "devices")
    for node in nodes:
        try:
            d = os.path.realpath(os.path.join(sys_root, "class", "video4linux", os.path.basename(node), "device"))
            while d.startswith(sys_devices) and not os.path.exists(os.path.join(d, "idVendor")):
                parent = os.path.dirname(d)
                if parent == d:
                    break
                d = parent  # climb from the USB interface to the USB device
            if not os.path.exists(os.path.join(d, "idVendor")):
                res[node] = None
                continue
            with open(os.path.join(d, "power", "control")) as f:
                auto = f.read().strip() == "auto"
            with open(os.path.join(d, "power", "runtime_status")) as f:
                status = f.read().strip()
            res[node] = (status == "active") if auto else None
        except OSError:
            res[node] = None
    return res


def camera_holders(nodes: list[str], proc_root: str = "/proc", uid: int | None = None) -> list[dict]:
    """Processes of the current user holding a capture node open. Scans ``/proc/<pid>/fd`` symlinks only (13-23 ms
    for ~250 processes). EACCES (sandboxed / non-dumpable processes) is skipped silently: a camera held by such an
    app is invisible to this method, which is why the USB state is consulted too."""
    wanted = set(nodes)
    if not wanted:
        return []
    me = os.getuid() if uid is None else uid
    out: list[dict] = []
    try:
        entries = list(os.scandir(proc_root))
    except OSError:
        return []
    for e in entries:
        if not e.name.isdigit():
            continue
        try:
            if e.stat().st_uid != me:
                continue
            fds = os.listdir(os.path.join(proc_root, e.name, "fd"))
        except OSError:
            continue  # vanished, or hardened against ptrace
        for fd in fds:
            try:
                target = os.readlink(os.path.join(proc_root, e.name, "fd", fd))
            except OSError:
                continue
            if target in wanted:
                comm = ""
                try:
                    with open(os.path.join(proc_root, e.name, "comm")) as f:
                        comm = f.read().strip()
                except OSError:
                    pass
                out.append({"name": comm[:80], "binary": comm.lower()[:80], "pid": int(e.name)})
                break
    return out


def camera_state(sys_root: str = "/sys", udev_root: str = "/run/udev/data", proc_root: str = "/proc",
                 uid: int | None = None) -> dict:
    """``{"active": bool | None, "apps": [...]}``. Cheap USB pre-check first; the /proc scan only runs when a camera
    might be streaming. No camera at all is a definite "not in use", not unknown."""
    try:
        nodes = capture_video_nodes(sys_root, udev_root)
        if not nodes:
            return {"active": False, "apps": []}
        states = camera_streaming(nodes, sys_root)
        if states and all(v is False for v in states.values()):
            return {"active": False, "apps": []}
        holders = camera_holders(nodes, proc_root, uid)
        if holders:
            return {"active": True, "apps": holders}
        if any(v is True for v in states.values()):
            return {"active": True, "apps": []}  # streaming, but the holder is not visible to us (sandboxed app)
        return {"active": False, "apps": []}
    except Exception as exc:  # noqa: BLE001 - a broken sysfs must never take the poller down
        log.warning("camera probe failed: %s", type(exc).__name__)
        return {"active": None, "apps": []}


# -------------------------------------------------------------------------------------------------- snapshot


def _dedupe(apps: list[dict]) -> list[dict]:
    seen, out = set(), []
    for a in apps:
        key = (a.get("binary"), a.get("pid"))
        if key not in seen:
            seen.add(key)
            out.append(a)
    return out


def build_snapshot(ts: float, audio: dict | None, camera: dict | None) -> dict:
    """Assemble the poller snapshot from the raw probe results (either may be None = unknown)."""
    audio = audio or {}

    def part(streams: list | None) -> dict:
        if streams is None:
            return {"active": None, "apps": []}
        return {"active": bool(streams), "apps": _dedupe(streams)}

    cam = camera if isinstance(camera, dict) else {"active": None, "apps": []}
    return {"ts": ts, "mic": part(audio.get("mic")), "camera": {"active": cam.get("active"), "apps": _dedupe(cam.get("apps") or [])},
            "speaker": part(audio.get("playback"))}


class SignalPoller(threading.Thread):
    """Polls the probes every ``interval`` seconds and calls ``on_snapshot(snapshot)``.

    Never crashes (every probe and the callback run inside try/except), tolerates a missing ``pactl`` or camera
    (reported as unknown / not in use), and is stoppable: :meth:`stop` signals the loop and joins the thread.
    ``meetings.enabled: false`` makes it idle without polling so a disabled feature costs nothing."""

    def __init__(self, on_snapshot: Callable[[dict], None], cfg_loader: Callable[[], dict] = config.load_cached, *,
                 interval: float = POLL_INTERVAL_S, audio: Callable[[], dict] | None = None,
                 camera: Callable[[], dict] | None = None, clock: Callable[[], float] = time.time) -> None:
        super().__init__(name="kiply-signals", daemon=True)
        self._on_snapshot = on_snapshot
        self._cfg_loader = cfg_loader
        self._interval = max(0.01, float(interval))
        self._audio = audio or audio_streams
        self._camera = camera or camera_state
        self._clock = clock
        self._stop_event = threading.Event()

    def poll_once(self) -> dict | None:
        """One poll; returns the snapshot handed to the callback (None when meetings are disabled)."""
        try:
            if not config.get(self._cfg_loader(), "meetings.enabled", True):
                return None
        except Exception:  # noqa: BLE001
            pass  # a broken config loader must not stop detection: keep polling
        try:
            audio = self._audio()
        except Exception as exc:  # noqa: BLE001
            log.warning("audio probe failed: %s", type(exc).__name__)
            audio = None
        try:
            camera = self._camera()
        except Exception as exc:  # noqa: BLE001
            log.warning("camera probe failed: %s", type(exc).__name__)
            camera = None
        snap = build_snapshot(self._clock(), audio, camera)
        try:
            self._on_snapshot(snap)
        except Exception as exc:  # noqa: BLE001
            log.warning("signal consumer failed: %s", type(exc).__name__)
        return snap

    def run(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.poll_once()
            except Exception as exc:  # noqa: BLE001 - last line of defence
                log.warning("signal poll failed: %s", type(exc).__name__)
            self._stop_event.wait(self._interval)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self.is_alive() and threading.current_thread() is not self:
            self.join(timeout)
