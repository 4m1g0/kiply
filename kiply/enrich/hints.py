"""Work-package reference hints (SPEC 10.3).

Patterns: ``OP#<id>`` (or ``OP#<KEY>``), ``/work_packages/<id>`` (or ``/work_packages/<KEY>``) and semantic keys
``[A-Z][A-Z0-9]{1,9}-<n>`` (case-insensitive in branch names: ``apex-17`` -> ``APEX-17``). The one extractor of the app:
``gitevidence.extract_hints`` (commits, branches, pull requests) is this one with dicts for hints.

Semantic keys are only trusted for project identifiers OpenProject knows (``set_known_project_identifiers``, filled
from the client). Until that list exists a built-in exclusion list keeps ``UTF-8``, ``SHA-256``, ``CVE-2024`` and
friends from becoming hints; keys resolve to numeric ids later (and a wrong guess costs one cached 404).

Hints are derived from text that is going to be PERSISTED anyway (final facets), never from redacted content.
"""

from __future__ import annotations

import re
import threading
from typing import Any, Iterable

from .. import config
from ..model import Hint
from . import _common as C

SOURCES = ("title", "branch", "url", "commit", "pr", "file", "cwd", "calendar")
_MAX_HINTS = 12
_TEXT_CAP = 2000

# Prefixes that look like project identifiers but are standards, algorithms, hardware or commit-subject verbs.
FALLBACK_EXCLUDED = frozenset(
    {
        "UTF", "ISO", "CVE", "ESP", "SHA", "RFC", "AES", "RSA", "DES", "MD", "TLS", "SSL", "SSH", "USB", "GPIO", "UART",
        "SPI", "I2C", "ADC", "DAC", "PWM", "IEEE", "ANSI", "ECMA", "HTTP", "HTTPS", "BCP", "STD", "PEP", "CRC", "SHA3",
        "CVSS", "CWE", "COVID", "WIN", "MAC", "IOS", "LTE", "NBIOT", "GSM", "GPS", "GNSS", "PCI", "PCIE", "SATA",
        "COPY", "REVERT", "ADOPT", "ISSUE", "ML", "FIX", "FEAT", "FEATURE", "BUG", "HOTFIX", "STEP", "PART", "ITEM",
        "PAGE", "TOP", "LINE", "GPT", "LLM", "RTOS", "ARM", "NO", "OK", "VER", "VERSION", "V", "REV", "BUILD", "TEST",
        "DOC", "DOCS", "CHORE", "REFACTOR", "PERF", "STYLE", "WIP", "PR", "RC", "BETA", "ALPHA",
    }
)

_KEY_UPPER = re.compile(r"(?<![A-Za-z0-9])([A-Z][A-Z0-9]{1,9})-(\d{1,7})(?![A-Za-z0-9])")
_KEY_BRANCH = re.compile(r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9]{1,9})[-_](\d{1,7})(?![A-Za-z0-9])")
_KEY_SPACED = re.compile(r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9]{1,9})[-_ ](\d{1,7})(?![A-Za-z0-9])")
_OP_ID = re.compile(r"\bOP#(\d{1,9})\b")
_OP_KEY = re.compile(r"\bOP#([A-Za-z][A-Za-z0-9]{1,9}-\d{1,7})(?![A-Za-z0-9])")
# a link inside a sentence ends with a space, a full stop or a bracket as often as with "/", "?" or "#"
_WP_URL = re.compile(r"/work_packages/(?:(\d{1,9})|([A-Za-z][A-Za-z0-9]{1,9}-\d{1,7}))(?![A-Za-z0-9])")

_known_lock = threading.Lock()
_known: frozenset[str] = frozenset()
_IDENT = re.compile(r"^[A-Z][A-Z0-9]{1,9}$")


def set_known_project_identifiers(ids: Iterable[str] | None) -> None:
    """Replace the set of OpenProject project identifiers (upper-cased, validated). An empty set returns to the
    built-in exclusion-list mode."""
    global _known
    cleaned: set[str] = set()
    try:
        for ident in ids or ():
            if isinstance(ident, str):
                up = ident.strip().upper()
                if _IDENT.match(up):
                    cleaned.add(up)
    except TypeError:
        cleaned = set()
    with _known_lock:
        _known = frozenset(cleaned)


def known_project_identifiers() -> frozenset[str]:
    return _known


def _accept(proj: str, known: frozenset[str], extra_excluded: frozenset[str]) -> bool:
    up = proj.upper()
    if known:
        return up in known
    return up not in FALLBACK_EXCLUDED and up not in extra_excluded


def extract_hints(*texts: Any, source: str = "title", cfg: dict | None = None, explicit_only: bool = False,
                  max_len: int = _TEXT_CAP) -> list[Hint]:
    """Hints found in ``texts`` (non-str items are skipped), de-duplicated by (kind, value), in order of first
    appearance. ``source`` labels where the text came from; upper-casing of lower-case keys happens for branches.
    ``explicit_only`` keeps just ``OP#...`` references and ``/work_packages/...`` links (a pull request body that merely
    mentions another ticket is not a statement that it belongs to it); ``max_len`` bounds the text scanned of each."""
    if source not in SOURCES:
        source = "title"
    known = _known
    extra: frozenset[str] = frozenset()
    if cfg:
        extra_raw = config.get(cfg, "tracking.hint_exclude_prefixes", [])
        extra = frozenset(x.strip().upper() for x in C.clean_list(extra_raw, 100, 20))
        cfg_known = config.get(cfg, "openproject.project_identifiers", None)
        if not known and isinstance(cfg_known, (list, tuple)):
            known = frozenset(x.strip().upper() for x in C.clean_list(cfg_known, 500, 20) if _IDENT.match(x.strip().upper()))
    lenient = source in ("branch", "pr")
    out: list[Hint] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, value: str) -> None:
        if len(out) < _MAX_HINTS and (kind, value) not in seen:
            seen.add((kind, value))
            out.append(Hint(kind=kind, value=value, source=source))

    for text in texts:
        if not isinstance(text, str) or not text:
            continue
        text = text[:max_len]
        found: list[tuple[int, str, str]] = []
        for m in _OP_ID.finditer(text):
            found.append((m.start(), "id", str(int(m.group(1)))))
        for m in _OP_KEY.finditer(text):
            if _accept(m.group(1).split("-")[0], known, extra):
                found.append((m.start(), "key", norm_key(m.group(1))))
        for m in _WP_URL.finditer(text):
            if m.group(1):
                found.append((m.start(), "id", str(int(m.group(1)))))
            elif _accept(m.group(2).split("-")[0], known, extra):
                found.append((m.start(), "key", norm_key(m.group(2))))
        if explicit_only:
            regex = None
        elif source == "branch":
            regex = _KEY_BRANCH
        elif source == "pr":
            regex = _KEY_SPACED
        else:
            regex = _KEY_UPPER
        for m in regex.finditer(text) if regex else ():
            if _accept(m.group(1), known, extra):
                found.append((m.start(), "key", f"{m.group(1).upper()}-{int(m.group(2))}"))
        found.sort(key=lambda item: item[0])
        for _pos, kind, value in found:
            add(kind, value)
    return out


def norm_key(key: str) -> str:
    """``apex-017`` -> ``APEX-17``."""
    proj, _, num = key.partition("-")
    return f"{proj.upper()}-{int(num)}"


# Facet name -> hint source, in the order hints are reported.
_FACET_SOURCES = (
    ("url", "url"), ("branch", "branch"), ("cwd", "cwd"), ("file", "file"), ("title", "title"),
    ("page_title", "title"), ("subject", "title"), ("chat", "title"), ("team", "title"), ("channel", "title"), ("meeting", "title"),
)


def hints_for_facets(facets: dict[str, Any], cfg: dict | None = None) -> list[dict[str, str]]:
    """The ``wp_hints`` value of an Activity: derived only from the facets that will be stored."""
    seen: set[tuple[str, str]] = set()
    out: list[dict[str, str]] = []
    done_texts: set[tuple[str, str]] = set()
    for facet, source in _FACET_SOURCES:
        value = facets.get(facet)
        if not isinstance(value, str) or not value or (source, value) in done_texts:
            continue
        done_texts.add((source, value))
        for hint in extract_hints(value, source=source, cfg=cfg):
            if (hint.kind, hint.value) not in seen:
                seen.add((hint.kind, hint.value))
                out.append({"kind": hint.kind, "value": hint.value, "source": hint.source})
    return out[:_MAX_HINTS]
