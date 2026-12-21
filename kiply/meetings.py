"""Meeting detection (SPEC 5.2 and 12.3): evidence evaluation plus the tracker that opens and closes meeting rows.

Two pieces:

* :func:`evaluate` is a pure function: window/tab hints (from ``enrich.meeting_hint``) and the latest
  :mod:`signals` snapshot go in, an :class:`Evidence` verdict comes out. It implements the decision table of
  SPEC 5.2: strong title evidence is a meeting whatever the audio says; otherwise a *weak* meeting needs the
  microphone AND the speaker of a conferencing-class process. Chrome's microphone stream only names "Chrome"
  (one audio-service process for every tab and PWA), so a browser microphone additionally has to be joined with a
  conferencing window or tab; a native call app (Zoom, teams-for-linux, ...) identifies itself.
  A room page in a browser (a Meet lobby, a "You left the meeting" page, a stale Zoom link) says nothing about a call
  that is happening, so such a hint is only *corroborated* by something that is: the tab is audible, the microphone is
  in use by a browser or call app, or the camera is on (the speaker alone counts only when no tab reports its own
  audio). Uncorroborated evidence is *provisional*: it never starts a meeting and never extends one.
  Besides the verdict, :func:`evaluate` says whether a call that is already running *goes on* (``Evidence.sustain``):
  its window or tab is still open (focused or not, a background tab included) and the browser or the call app still
  uses the microphone or the camera. That keeps a meeting whose window is in the background (screen sharing, working in
  another app) in one piece; it never starts one.
* :class:`MeetingTracker` is the state machine. It starts a meeting after 15 s of evidence (a weak one after
  ``2 x min_duration_s``), bridges evidence gaps shorter than ``meetings.end_grace_s`` (or, while provisional
  evidence persists, up to ``PROVISIONAL_HOLD_S``: a silent stretch inside a call), ends it with ``end_ts`` = the last
  corroborated evidence (grace excluded), discards meetings shorter than ``min_duration_s``, upgrades the
  title when better evidence appears and keeps at most one open row. One call is one row: a new call key from the
  Teams page alone does not end it (the page re-renders its call controls during a call). A run ends early only for
  *another meeting*: a strong name the run never had, or, after a break in the evidence or with a new call key, the next
  calendar event once the run's own event is over. The calendar names the row after the busy event the call overlaps
  most, re-evaluated while the call runs. Its state lives in a plain :class:`MeetingState` object so the sessionizer can
  snapshot it for out-of-order replays.

The tracker never builds ctx_key/label/facets itself: ``enrich.meeting_activity`` owns them (SPEC 3). Rows are
written through a ``store`` object (``insert/update/delete/advance``, see ``sessionizer.RowStore``).
:func:`merge_split_meetings` repairs history recorded while one call could be split into several rows (daemon start).
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, is_dataclass
from typing import Any, Callable

from . import config
from .model import DETECTED_MEETING_APPS
from .signals import BROWSER_BINARIES, NATIVE_CALL_APPS
from .timeutil import local_day, q

START_AFTER_S = 15.0       # evidence must last this long before a meeting row exists
UNKNOWN_MAX_S = 60.0       # unknown evidence (pactl hiccup) is neutral for at most this long
SIGNALS_STALE_S = 20.0     # a snapshot older than this (poller dead) counts as "no audio evidence"
PROVISIONAL_HOLD_S = 300.0  # uncorroborated evidence keeps a running meeting open for at most this long (never extends it)
BREAK_S = 15.0             # no corroborated evidence for this long is a break: the next calendar event may be another meeting
CALENDAR_SLACK_S = 300.0   # the next event may start this much before the previous one ends, or after the call resumes
CALENDAR_RECHECK_S = 30.0  # how often a running meeting asks the calendar which event it overlaps most
CALL_TITLE = "Call"
EVIDENCE_ORDER = ("title", "mic", "camera", "speaker", "calendar")
# Rank of the best title seen: Call < weak title < strong title < calendar event.
RANK_CALL, RANK_WEAK, RANK_STRONG, RANK_CALENDAR = 0, 1, 2, 3


def json_default(obj: Any) -> Any:
    if is_dataclass(obj) and not isinstance(obj, type):
        return asdict(obj)
    if isinstance(obj, (set, frozenset, tuple)):
        return list(obj)
    return str(obj)


def dumps_json(obj: Any) -> str:
    """Compact, key-sorted JSON that keeps non-ASCII text readable (so a scrub can match it with LIKE)."""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=json_default)


# --------------------------------------------------------------------------------------------------- evidence


@dataclass(frozen=True)
class Evidence:
    hit: bool
    strong: bool = False
    app: str | None = None
    title: str | None = None
    title_rank: int = RANK_CALL
    names: tuple[str, ...] = ()
    corroborated: bool = True   # False: a browser room page that nothing confirms is a live call (provisional)
    key: str | None = None      # which call a page reported (the same key: the same call, whatever its name does)
    titles: tuple[str, ...] = ()  # every strong (not weakly named) title of this evidence: another meeting has none of the run's
    all_titles: tuple[str, ...] = ()  # every title of this evidence, weak window titles too (never the chat a call started in)
    sustain: bool = False       # a running meeting goes on: its window or tab is open, the call still uses the mic or camera


class _Unknown:
    """Sentinel: the evidence could not be determined (sound server unreachable). Neutral for a bounded time."""

    def __repr__(self) -> str:  # pragma: no cover
        return "UNKNOWN"


UNKNOWN = _Unknown()
NO_EVIDENCE = Evidence(False)


def normalise_app(app: Any) -> str:
    """The ``meeting_app`` of a detected meeting, one of ``model.DETECTED_MEETING_APPS`` (``manual`` belongs to the blocks the
    user draws, never to a detected call)."""
    a = str(app or "").lower()
    return a if a in DETECTED_MEETING_APPS else "other"


def norm_title(text: Any) -> str:
    """A meeting name compared as a name: case and spacing aside."""
    return " ".join(str(text or "").split()).casefold()


def _provider(binary: str) -> str:
    return normalise_app(NATIVE_CALL_APPS.get(binary))


def _pick(hints: list[dict]) -> dict:
    """Best hint: one that carries a title, then the one of the focused window."""
    return max(hints, key=lambda h: (bool(h.get("title")), bool(h.get("focused"))))


def evaluate(hints: list[dict] | tuple | None, sig: dict | None, *, now: float,
             stale_s: float = SIGNALS_STALE_S) -> Evidence | _Unknown:
    """Decision table of SPEC 5.2. ``hints`` are dicts ``{"app","title","strength","focused"}`` plus, for hints that
    come from a browser page, ``"room": True`` and (when the page is a tab the extension reports) ``"audible"``. The hint of a
    conferencing tab that is neither active nor audible carries ``"background": True``: it only says that the call's tab is
    still open (``Evidence.sustain``). ``sig`` is the latest poller snapshot (or None)."""
    every = [h for h in (hints or ()) if isinstance(h, dict) and h.get("strength") in ("strong", "weak")]
    clean = [h for h in every if not h.get("background")]
    strong = [h for h in clean if h["strength"] == "strong"]
    fresh = (isinstance(sig, dict) and isinstance(sig.get("ts"), (int, float)) and not isinstance(sig.get("ts"), bool)
             and now - sig["ts"] <= stale_s)

    def part(name: str) -> tuple[bool | None, list[str]]:
        if not fresh:
            return False, []
        p = sig.get(name)  # type: ignore[union-attr]
        if not isinstance(p, dict):
            return None, []
        active = p.get("active")
        apps = [str(a.get("binary") or a.get("name") or "").lower() for a in (p.get("apps") or []) if isinstance(a, dict)]
        return (active if isinstance(active, bool) else None), apps

    def caller(app: str) -> bool:
        return app in NATIVE_CALL_APPS or app in BROWSER_BINARIES

    mic_a, mic_apps = part("mic")
    cam_a, cam_apps = part("camera")
    spk_a, spk_apps = part("speaker")
    native = [a for a in mic_apps if a in NATIVE_CALL_APPS]
    browser = [a for a in mic_apps if a in BROWSER_BINARIES]
    mic_rel = mic_a is True and bool(native or browser)
    spk_rel = spk_a is True and any(caller(a) for a in spk_apps)
    # the camera as the call's: a browser or a call app holds it, or its holder cannot be seen (a sandboxed app)
    cam_rel = cam_a is True and (not cam_apps or any(caller(a) for a in cam_apps))
    extras = [n for n, on in (("mic", mic_rel), ("camera", cam_a is True), ("speaker", spk_rel)) if on]
    # A running call goes on while its window or tab is open anywhere (focused or not, a background tab too) and the browser or
    # the call app still uses the microphone or the camera. It never starts a meeting (``MeetingTracker.observe``).
    sustain = bool(every) and (mic_rel or cam_rel)
    # A tab's own "audible" flag is the only audio fact that belongs to a page. While the extension reports tabs, the
    # speaker stream (one entry per browser, not per tab) says nothing about a particular room page.
    tabs = [h for h in clean if "audible" in h]
    heard = any(h["audible"] is True for h in tabs)   # a conferencing tab is playing: its window title is corroborated too
    # every name in sight (the chat a call was started from is no name of the meeting: it changes with the page)
    all_titles = tuple(dict.fromkeys(h["title"] for h in clean
                                     if isinstance(h.get("title"), str) and h["title"] and not h.get("weak_name")))

    def vouched(h: dict) -> bool:
        if not h.get("room") or h.get("audible") is True or mic_rel or cam_a is True:
            return True
        return "audible" not in h and (heard or (not tabs and spk_rel))

    if strong:
        good = [h for h in strong if vouched(h)]
        best = _pick(good or strong)
        title = best.get("title") or None
        rank = RANK_CALL if not title else RANK_WEAK if best.get("weak_name") else RANK_STRONG
        key = next((h["key"] for h in (good or strong) if isinstance(h.get("key"), str) and h["key"]), None)
        titles = tuple(dict.fromkeys(h["title"] for h in (good or strong)
                                     if isinstance(h.get("title"), str) and h["title"] and not h.get("weak_name")))
        return Evidence(True, True, normalise_app(best.get("app")), title, rank, ("title", *extras), corroborated=bool(good),
                        key=key, titles=titles, all_titles=all_titles, sustain=sustain)
    # Weak case. A browser microphone cannot be tied to a tab or PWA, so it needs a conferencing window/tab; and since
    # the microphone and speaker may belong to any other tab, a *tab* has to be audible itself to be that window/tab.
    if mic_rel and spk_rel and (native or clean):
        good = [h for h in clean if not h.get("room") or h.get("audible") is True
                or ("audible" not in h and (heard or not tabs))]
        pool = good or ([] if native else clean)
        best = _pick(pool) if pool else None
        title = (best.get("title") or None) if best else None
        app = normalise_app(best.get("app")) if best and best.get("app") else _provider(native[0]) if native else "other"
        return Evidence(True, False, app, title, RANK_WEAK if title else RANK_CALL, tuple(extras),
                        corroborated=bool(native or good), all_titles=all_titles, sustain=sustain)
    if sustain:
        return Evidence(False, names=tuple(n for n, on in (("mic", mic_rel), ("camera", cam_rel)) if on), sustain=True)
    if fresh and ((mic_a is None and spk_a is not False) or (spk_a is None and mic_a is not False)):
        return UNKNOWN
    return NO_EVIDENCE


# ----------------------------------------------------------------------------------------------------- tracker


class MeetingState:
    """Mutable tracker state. Plain attributes only so :meth:`clone` can snapshot it."""

    def __init__(self) -> None:
        self.first_seen: float | None = None   # first evidence of the current run
        self.last_ev: float | None = None      # last evidence
        self.run_strong = False
        self.unknown_since: float | None = None
        self.credit = 0.0                      # unknown time (bounded) that must not run the end-grace clock
        self.bridge_to: float | None = None    # newest provisional observation since last_ev (bridges a silent stretch)
        self.cur: dict | None = None           # the open meeting row
        self.chain: list[dict] = []            # earlier rows of the same meeting (split at midnight)
        self.rank = RANK_CALL
        self.title: str | None = None
        self.app: str | None = None
        self.names: list[str] = []
        self.key: str | None = None            # the call key of the current run (Evidence.key)
        self.ev_titles: list[str] = []         # every strong name the run had (norm_title): another one is another meeting
        self.cal: dict | None = None           # the calendar event naming the row {uid, title, start, end}
        self.cal_at: float | None = None       # when the calendar was last asked

    def clone(self) -> "MeetingState":
        """A snapshot for out-of-order replays (rows are flat dicts of scalars, so one level of copying is enough)."""
        new = MeetingState.__new__(MeetingState)
        new.__dict__.update(self.__dict__)
        new.cur = None if self.cur is None else dict(self.cur)
        new.chain = [dict(r) for r in self.chain]
        new.names = list(self.names)
        new.ev_titles = list(self.ev_titles)
        new.cal = None if self.cal is None else dict(self.cal)
        return new

    def reset_run(self) -> None:
        self.first_seen = self.last_ev = self.bridge_to = None
        self.credit = 0.0
        self.run_strong = False
        self.rank = RANK_CALL
        self.title = self.app = None
        self.names = []
        self.key = None
        self.ev_titles = []
        self.cal = None
        self.cal_at = None
        self.cur = None
        self.chain = []


def _ordered(names: list[str] | set[str]) -> list[str]:
    return [n for n in EVIDENCE_ORDER if n in names]


def _event_of(raw: Any) -> dict | None:
    """The calendar event a stored meeting row names (``calendar_event`` JSON), or None."""
    try:
        e = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None
    if not isinstance(e, dict):
        return None

    def num(v: Any) -> float | None:
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    return {"uid": e.get("uid") if isinstance(e.get("uid"), str) else None, "title": e.get("title"),
            "start": num(e.get("start")), "end": num(e.get("end"))}


def merge_split_meetings(conn: Any, cfg: dict) -> int:
    """Repair history recorded while one call could be stored as several rows: consecutive CLOSED detected meeting rows of
    the same meeting (``ctx_key`` and ``app``) on the same local day, no more than ``meetings.end_grace_s`` apart, become one
    row. The first row keeps its id and grows to the end of the last one (times only grow inside the span the rows had
    together, and assignments and pushes are by time); its evidence is the union of theirs. Blocks the user drew, open rows
    and rows of another meeting in between are never touched, and a row split at midnight stays split. Idempotent: a second
    run finds nothing. Returns how many rows were merged away. Run at daemon start, before the sessionizer opens."""
    grace = float(config.get(cfg, "meetings.end_grace_s", 45))
    rows = conn.execute(
        "SELECT id, day, start_ts, end_ts, app, ctx_key, evidence, calendar_event, closed FROM meetings"
        " WHERE app != 'manual' ORDER BY start_ts, id").fetchall()
    groups: list[list] = []
    run: list = []
    for r in rows:
        prev = run[-1] if run else None
        if (prev is not None and r[8] == 1 and r[1] == prev[1] and r[4] == prev[4] and r[5] == prev[5]
                and -0.001 <= r[2] - prev[3] <= grace):
            run.append(r)
            continue
        if len(run) > 1:
            groups.append(run)
        run = [r] if r[8] == 1 else []   # an open row ends a run: the sessionizer may still continue it
    if len(run) > 1:
        groups.append(run)
    if not groups:
        return 0
    merged = 0
    own_txn = not conn.in_transaction
    if own_txn:
        conn.execute("BEGIN IMMEDIATE")
    try:
        for run in groups:
            head, tail = run[0], run[1:]
            names: set[str] = set()
            for r in run:
                try:
                    got = json.loads(r[6] or "[]")
                except ValueError:
                    got = []
                names.update(n for n in (got if isinstance(got, list) else []) if isinstance(n, str))
            event = next((r[7] for r in run if r[7]), None)
            conn.execute("UPDATE meetings SET end_ts = ?, evidence = ?, calendar_event = ? WHERE id = ?",
                         (max(r[3] for r in run), dumps_json(_ordered(names) + sorted(names - set(EVIDENCE_ORDER))), event,
                          head[0]))
            conn.executemany("DELETE FROM meetings WHERE id = ?", [(r[0],) for r in tail])
            merged += len(tail)
        if own_txn:
            conn.execute("COMMIT")
    except BaseException:
        if own_txn and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return merged


class MeetingTracker:
    """Stateless logic over a :class:`MeetingState`. ``enrich`` provides ``meeting_activity``; ``calendar`` is an
    optional ``callable(start_ts, end_ts) -> [{"uid","title","start","end"}, ...]``: the busy, timed calendar events that
    overlap ``[start_ts, end_ts]`` (free, transparent and all-day ones are skipped here too). It NAMES a meeting (the event
    the call overlaps most) and tells back-to-back meetings apart; it never makes one."""

    def __init__(self, store: Any, enrich: Any, calendar: Callable[[float, float], Any] | None = None) -> None:
        self.store = store
        self.enrich = enrich
        self.calendar = calendar

    # ------------------------------------------------------------------ helpers
    def _activity(self, app: str, title: str, cfg: dict) -> tuple[str, str, str]:
        """(label, ctx_key, facets_json) from enrich.meeting_activity, with a safe fallback."""
        try:
            act = self.enrich.meeting_activity(app, title, cfg)
            facets = dict(act.facets)
            facets.setdefault("app", "meeting")
            facets["track"] = "meeting"
            return str(act.label)[:300], str(act.ctx_key)[:500], dumps_json(facets)
        except Exception:  # noqa: BLE001 - enrich bugs must not stop meeting detection
            facets = {"app": "meeting", "track": "meeting", "meeting_app": app, "meeting": title}
            return f"Meeting · {title}"[:300], f"meeting|{app}|{title}"[:500], dumps_json(facets)

    def _cfg(self, cfg: dict) -> tuple[bool, float, float]:
        enabled = bool(config.get(cfg, "meetings.enabled", True))
        min_d = float(config.get(cfg, "meetings.min_duration_s", 60))
        grace = float(config.get(cfg, "meetings.end_grace_s", 45))
        return enabled, min_d, grace

    # ------------------------------------------------------------------ public
    def observe(self, ms: MeetingState, t: float, ev: Evidence | _Unknown, cfg: dict) -> None:
        """Feed one evaluation at time ``t`` (sample ts or the tick clock). Times must be non-decreasing."""
        enabled, min_d, grace = self._cfg(cfg)
        if not enabled:
            self.close_open(ms, cfg)
            return
        if isinstance(ev, _Unknown):
            if ms.unknown_since is None:
                ms.unknown_since = t
            if t - ms.unknown_since <= UNKNOWN_MAX_S:
                return  # neutral: can neither end nor extend a meeting
            ev = NO_EVIDENCE  # unknown for too long (pactl missing): treat as no evidence so meetings can end
        else:
            if ms.unknown_since is not None:
                # A bounded unknown period is neutral: it must not run the end-grace clock either, otherwise a sound
                # server hiccup in the middle of a call would split it in two.
                ms.credit += min(max(t - ms.unknown_since, 0.0), UNKNOWN_MAX_S)
            ms.unknown_since = None
        if ms.cur is not None and ev.sustain and not (ev.hit and ev.corroborated):
            # The call goes on in the background: its window or tab is open (the user shares the screen or works in another
            # app) and the browser or the call app still uses the microphone or the camera. That extends the meeting as
            # corroborated evidence; it can neither start one nor revive one whose grace has run out.
            self._expire(ms, t, cfg, min_d, grace)
            if ms.cur is not None:
                self._sustain(ms, t, ev, cfg)
                return
        if ev.hit and not ev.corroborated:
            # Provisional: neither starts nor extends a meeting. It only keeps a running one from ending while a quiet
            # stretch of a call lasts; a page left open after the call runs out of hold and the meeting ends at its
            # last corroborated evidence.
            if ms.last_ev is not None and t - ms.last_ev <= max(PROVISIONAL_HOLD_S, grace):
                if ms.bridge_to is None or t > ms.bridge_to:
                    ms.bridge_to = t
                return
            ms.bridge_to = None
            self._expire(ms, t, cfg, min_d, grace)
            return
        self._expire(ms, t, cfg, min_d, grace)
        if ev.hit:
            self._hit(ms, t, ev, cfg, min_d)

    def close_open(self, ms: MeetingState, cfg: dict) -> None:
        """Close the open meeting at its last evidence (pause, feature disabled)."""
        _, min_d, _ = self._cfg(cfg)
        if ms.cur is not None:
            self._finish(ms, min_d)
        ms.reset_run()

    def current(self, ms: MeetingState) -> dict | None:
        return ms.cur

    def load(self, ms: MeetingState, conn: Any, t: float, cfg: dict) -> None:
        """Restart handling (SPEC 5.1): re-read open meeting rows. The newest continues when ``t`` is within
        ``end_grace_s + max_gap_s`` of its ``end_ts``; every other open row is closed (a crash can leave several)."""
        _, min_d, grace = self._cfg(cfg)
        gap = float(config.get(cfg, "tracking.max_gap_s", 20))
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM meetings WHERE closed = 0 AND app != 'manual' ORDER BY id").fetchall()]
        if not rows:
            return
        newest = rows[-1]
        for r in rows[:-1]:
            self.store.update("meetings", r, closed=1)
        if -1.0 <= t - newest["end_ts"] <= grace + gap:
            try:
                names = [n for n in json.loads(newest.get("evidence") or "[]") if isinstance(n, str)]
            except ValueError:
                names = []
            cal = _event_of(newest.get("calendar_event"))
            rank = RANK_CALENDAR if cal is not None else (
                RANK_CALL if newest.get("title") in (None, CALL_TITLE) else RANK_WEAK)
            newest["_rank"] = rank
            ms.cur = newest
            ms.chain = []
            ms.first_seen = newest["start_ts"]
            ms.last_ev = newest["end_ts"]
            ms.run_strong = "title" in names
            ms.rank, ms.title, ms.app, ms.names = rank, newest.get("title"), newest.get("app"), names
            # The stored title may be a weak one (the chat a call started in): it is not known as one of the run's strong names,
            # so a strong name that arrives after the restart names this meeting instead of starting another one.
            ms.cal, ms.ev_titles = cal, []
        else:
            ms.cur = newest
            ms.chain = []
            self._finish(ms, min_d)
            ms.reset_run()

    # ------------------------------------------------------------------ transitions
    def _expire(self, ms: MeetingState, t: float, cfg: dict, min_d: float, grace: float) -> None:
        if ms.last_ev is None:
            return
        ref = ms.last_ev if ms.bridge_to is None else max(ms.last_ev, ms.bridge_to)
        if t - ref - ms.credit < grace:
            return
        if ms.cur is not None:
            self._finish(ms, min_d)
        ms.reset_run()  # an abandoned pending run, or a finished meeting

    def _another_meeting(self, ms: MeetingState, t: float, ev: Evidence) -> bool:
        """Whether ``ev`` belongs to another meeting than the run in progress (back-to-back meetings with no gap long enough
        for the grace to end the first one).

        * The same call key is the same call, whatever its name does (a rename, the meeting chat's name replacing the page's).
        * A strong name the run never had, while none of the run's strong names is in the evidence any more, is another
          meeting: "Daily standup", a short gap, then "Customer review" (unless the calendar event that names the run is still
          on for more than ``CALENDAR_SLACK_S``: then it is the same meeting renamed). A new call key alone is not: Teams
          re-renders its call controls during a call (back to the meeting stage, the screen shared) and the page then counts
          a new call.
        * After a break in the evidence (``BREAK_S``) or with a new call key, the next calendar event once the run's own event is
          over is another meeting too (a call with no name of its own)."""
        if ms.first_seen is None:
            return False
        if ev.key and ms.key and ev.key == ms.key:
            return False
        new = {norm_title(x) for x in ev.titles if norm_title(x)}
        seen = new | {norm_title(x) for x in ev.all_titles}   # a name of the run still in sight (a weak window title too)
        own = ms.cal
        event_on = own is not None and own.get("end") is not None and own["end"] - CALENDAR_SLACK_S > t
        if new and ms.ev_titles and not seen & set(ms.ev_titles) and not event_on:
            # (while the calendar event that names the run is still on, a name that changes is the same meeting renamed)
            return True
        key_changed = bool(ev.key and ms.key and ev.key != ms.key)
        broke = ms.last_ev is not None and t - ms.last_ev >= BREAK_S
        return (key_changed or broke) and self._calendar_moved_on(ms, t)

    def _hit(self, ms: MeetingState, t: float, ev: Evidence, cfg: dict, min_d: float) -> None:
        if self._another_meeting(ms, t, ev):
            # The previous meeting is over at its last evidence, even though the microphone, the camera and the speaker never
            # stopped in between (one meeting joined right after another).
            if ms.cur is not None:
                self._finish(ms, min_d)
            ms.reset_run()
        if ev.key:
            ms.key = ev.key
        for x in ev.titles:
            n = norm_title(x)
            if n and n not in ms.ev_titles:
                ms.ev_titles.append(n)
        if ms.last_ev is None or t > ms.last_ev:
            ms.last_ev = t
            ms.credit = 0.0
            ms.bridge_to = None
        if ms.first_seen is None:
            ms.first_seen = t
        ms.run_strong = ms.run_strong or ev.strong
        for n in ev.names:
            if n not in ms.names:
                ms.names.append(n)
        if ev.title and ev.title_rank > ms.rank:
            ms.rank, ms.title = ev.title_rank, ev.title
            ms.app = ev.app or ms.app
        elif ev.app and ev.app != "other" and ms.app in (None, "other"):
            ms.app = ev.app
        if ms.cur is None:
            need = START_AFTER_S if ms.run_strong else max(START_AFTER_S, 2.0 * min_d)
            if t - ms.first_seen >= need:
                self._create(ms, t, cfg)
        else:
            self._update(ms, t, cfg)

    def _sustain(self, ms: MeetingState, t: float, ev: Evidence, cfg: dict) -> None:
        """The open meeting goes on to ``t`` (``Evidence.sustain``): corroborated, so it extends ``end_ts``."""
        if ms.last_ev is None or t > ms.last_ev:
            ms.last_ev = t
            ms.credit = 0.0
            ms.bridge_to = None
        for n in ev.names:
            if n not in ms.names:
                ms.names.append(n)
        self._update(ms, t, cfg)

    def _create(self, ms: MeetingState, t: float, cfg: dict) -> None:
        app = normalise_app(ms.app)
        title = ms.title or CALL_TITLE
        label, ctx, facets = self._activity(app, title, cfg)
        start = q(ms.first_seen)  # type: ignore[arg-type]
        row = {"day": local_day(start), "start_ts": start, "end_ts": start, "app": app, "title": title, "label": label,
               "ctx_key": ctx, "facets": facets, "evidence": dumps_json(_ordered(ms.names)), "calendar_event": None,
               "closed": 0, "_rank": ms.rank}
        self.store.insert("meetings", row)
        heads: list[dict] = []
        row = self.store.advance("meetings", row, q(t), head_updates={"closed": 1}, heads=heads)
        ms.cur, ms.chain = row, heads
        ms.cal = ms.cal_at = None
        self._calendar(ms, t, cfg)

    def _update(self, ms: MeetingState, t: float, cfg: dict) -> None:
        row = ms.cur
        assert row is not None
        heads: list[dict] = []
        new = self.store.advance("meetings", row, q(t), head_updates={"closed": 1}, heads=heads)
        if heads:
            ms.chain.extend(heads)
        row = ms.cur = new
        ev_json = dumps_json(_ordered(ms.names))
        if ev_json != row.get("evidence"):
            self.store.update("meetings", row, evidence=ev_json)
        app = normalise_app(ms.app)
        if ms.rank > row["_rank"] or (row["app"] == "other" and app != "other"):
            title = ms.title or CALL_TITLE
            label, ctx, facets = self._activity(app, title, cfg)
            self.store.update("meetings", row, app=app, title=title, label=label, ctx_key=ctx, facets=facets)
            row["_rank"] = ms.rank
        if ms.cal_at is None or t - ms.cal_at >= CALENDAR_RECHECK_S:
            self._calendar(ms, t, cfg)

    def _events(self, start: float, end: float) -> list[dict]:
        """The busy, timed calendar events overlapping ``[start, end]`` as ``{uid, title, start, end}`` (title cleaned); a
        failing or odd answer is no event. Free, transparent and all-day events never name a call."""
        if self.calendar is None:
            return []
        try:
            got = self.calendar(start, end)
        except Exception:  # noqa: BLE001 - the calendar only names meetings: it must never stop detection
            return []
        out = []
        for e in (got if isinstance(got, (list, tuple)) else [got] if isinstance(got, dict) else []):
            if not isinstance(e, dict) or not isinstance(e.get("title"), str) or not e["title"].strip():
                continue
            s, en = e.get("start"), e.get("end")
            if isinstance(s, bool) or isinstance(en, bool) or not isinstance(s, (int, float)) or not isinstance(en, (int, float)):
                continue
            if en <= s or e.get("all_day") or e.get("transparent") or str(e.get("busy") or "").upper() == "FREE":
                continue
            out.append({"uid": e.get("uid") if isinstance(e.get("uid"), str) else None, "title": e["title"].strip()[:200],
                        "start": float(s), "end": float(en)})
        return out

    def _best_event(self, start: float, end: float) -> dict | None:
        """The event that overlaps ``[start, end]`` most (ties: the one that starts nearest to ``start``)."""
        best, best_key = None, None
        for e in self._events(start, end):
            ov = min(end, e["end"]) - max(start, e["start"])
            if ov < 0 or (ov == 0 and not e["start"] <= start < e["end"]):
                continue
            key = (ov, -abs(e["start"] - start))
            if best_key is None or key > best_key:
                best, best_key = e, key
        return best

    def _calendar(self, ms: MeetingState, t: float, cfg: dict) -> None:
        """Name the meeting after the calendar event it overlaps most so far (optional), asked again while it runs: a call
        joined a few minutes early starts with the previous event's name and takes its own as soon as it overlaps it more.
        Only uid/title/start/end are kept: never a description or attendees."""
        row = ms.cur
        if self.calendar is None or row is None:
            return
        ms.cal_at = t
        start = ms.first_seen if ms.first_seen is not None else row["start_ts"]
        event = self._best_event(start, max(t, start))
        if event is None:
            return
        if ms.cal is not None and row["_rank"] >= RANK_CALENDAR and (ms.cal.get("uid"), ms.cal.get("start"), ms.cal.get("title")) == (
                event["uid"], event["start"], event["title"]):
            return
        title = event["title"]
        if "calendar" not in ms.names:
            ms.names.append("calendar")
        ms.rank, ms.title = RANK_CALENDAR, title
        app = normalise_app(ms.app)
        label, ctx, facets = self._activity(app, title, cfg)
        keep = {"uid": event["uid"], "start": event["start"], "end": event["end"], "title": title}
        ms.cal = keep
        self.store.update("meetings", row, app=app, title=title, label=label, ctx_key=ctx, facets=facets,
                          evidence=dumps_json(_ordered(ms.names)), calendar_event=dumps_json(keep))
        row["_rank"] = RANK_CALENDAR

    def _calendar_moved_on(self, ms: MeetingState, t: float) -> bool:
        """The run's own calendar event is over and the next one is starting: after a break (or with a new call key) the
        call at ``t`` is that next meeting. Only a run that really covered its event counts (at least half of it, or ten
        minutes): a call joined a few minutes before its own event merely touched the previous one."""
        own = ms.cal
        if (own is None or self.calendar is None or ms.first_seen is None or ms.last_ev is None or own.get("start") is None
                or own.get("end") is None):
            return False
        length = own["end"] - own["start"]
        covered = min(ms.last_ev, own["end"]) - max(ms.first_seen, own["start"])
        if length <= 0 or covered < min(0.5 * length, 600.0):
            return False
        for e in self._events(t, t + CALENDAR_SLACK_S):
            if (e["uid"], e["start"]) == (own.get("uid"), own.get("start")):
                continue
            if own["end"] - CALENDAR_SLACK_S <= e["start"] <= t + CALENDAR_SLACK_S and e["end"] > t:
                return True
        return False

    def _finish(self, ms: MeetingState, min_d: float) -> None:
        """Close the open meeting at its last evidence; discard it when shorter than ``min_duration_s``."""
        row = ms.cur
        if row is None:
            return
        first = ms.chain[0] if ms.chain else row
        if row["end_ts"] - first["start_ts"] < min_d:
            for r in (*ms.chain, row):
                self.store.delete("meetings", r)
        else:
            self.store.update("meetings", row, closed=1)
        ms.cur = None
        ms.chain = []
