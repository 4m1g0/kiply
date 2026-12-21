"""Minimal JSONC support for VS Code's ``settings.json`` (stdlib only).

VS Code settings are JSON with comments and trailing commas. We need two things and nothing more:
``loads`` (to know which keys exist) and ``insert_member`` (to add ONE key as text, so comments, key
order and formatting of everything else stay byte-for-byte identical). A tokenizer that understands
strings is the only correct way: ``//`` inside ``"https://example.com"`` is not a comment.
"""

from __future__ import annotations

import json
from typing import Iterator

Token = tuple[str, int, int]  # (kind, start, end)


class JSONCError(ValueError):
    pass


def tokens(text: str) -> Iterator[Token]:
    """Yield (kind, start, end); kinds: ws, line_comment, block_comment, string, punct, word."""
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in " \t\r\n﻿":
            j = i + 1
            while j < n and text[j] in " \t\r\n﻿":
                j += 1
            yield ("ws", i, j)
            i = j
        elif ch == "/" and text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            yield ("line_comment", i, j)
            i = j
        elif ch == "/" and text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j < 0:
                raise JSONCError("unterminated block comment")
            yield ("block_comment", i, j + 2)
            i = j + 2
        elif ch == '"':
            j = i + 1
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == '"':
                    break
                if text[j] == "\n":
                    raise JSONCError("unterminated string")
                j += 1
            if j >= n:
                raise JSONCError("unterminated string")
            yield ("string", i, j + 1)
            i = j + 1
        elif ch in "{}[],:":
            yield ("punct", i, i + 1)
            i += 1
        else:
            j = i + 1
            while j < n and text[j] not in " \t\r\n﻿{}[],:\"/":
                j += 1
            yield ("word", i, j)
            i = j


def strip_to_json(text: str) -> str:
    """Blank out comments (newlines kept) and drop trailing commas, leaving strict JSON."""
    toks = list(tokens(text))
    out: list[str] = []
    for idx, (kind, a, b) in enumerate(toks):
        piece = text[a:b]
        if kind in ("line_comment", "block_comment"):
            piece = "".join(c if c in "\r\n" else " " for c in piece)
        elif kind == "punct" and piece == ",":
            k = idx + 1
            while k < len(toks) and toks[k][0] in ("ws", "line_comment", "block_comment"):
                k += 1
            if k < len(toks) and toks[k][0] == "punct" and text[toks[k][1]] in "}]":
                piece = " "
        out.append(piece)
    return "".join(out)


def loads(text: str):
    try:
        return json.loads(strip_to_json(text).lstrip("﻿"))
    except json.JSONDecodeError as exc:
        raise JSONCError(f"invalid JSONC: {exc.msg}") from exc


def _eol(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def insert_member(text: str, key: str, value_literal: str, default_indent: str = "    ") -> str:
    """Return ``text`` with ``"key": value_literal`` inserted as the FIRST member of the top-level object.

    Inserting right after the opening brace avoids every trailing-comma / last-member / comment
    placement problem. An empty (or comments-only) document gets a fresh object appended after its
    comments. The caller verifies the result with :func:`loads` before writing anything."""
    toks = list(tokens(text))
    eol = _eol(text)
    member = f"{json.dumps(key)}: {value_literal}"
    idx = 0
    while idx < len(toks) and toks[idx][0] in ("ws", "line_comment", "block_comment"):
        idx += 1
    if idx >= len(toks):  # empty / whitespace / comments only
        base = text
        if base and not base.endswith(("\n", "\r")):
            base += eol
        return f"{base}{{{eol}{default_indent}{member}{eol}}}{eol}"
    kind, start, end = toks[idx]
    if not (kind == "punct" and text[start] == "{"):
        raise JSONCError("settings.json does not hold a JSON object")
    # first significant token after the brace decides "empty object" vs "has members"
    k = idx + 1
    while k < len(toks) and toks[k][0] in ("ws", "line_comment", "block_comment"):
        k += 1
    if k >= len(toks):
        raise JSONCError("unterminated object")
    has_members = not (toks[k][0] == "punct" and text[toks[k][1]] == "}")
    comma = "," if has_members else ""
    # same-line tail after the brace: skip blanks / one-line block comments / a // comment
    pos = end
    j = idx + 1
    while j < len(toks):
        tk, a, b = toks[j]
        if tk == "ws" and "\n" not in text[a:b]:
            pos = b
        elif tk == "block_comment" and "\n" not in text[a:b]:
            pos = b
        elif tk == "line_comment":
            pos = b
            j += 1
            break
        else:
            break
        j += 1
    rest_is_newline = pos >= len(text) or text[pos] in "\r\n"
    if not rest_is_newline:  # something else on the brace's line: compact style, stay inline
        return f"{text[:end]} {member}{comma}{text[end:]}"
    indent = default_indent
    if has_members:
        first_start = toks[k][1]
        line_start = text.rfind("\n", 0, first_start) + 1
        lead = text[line_start:first_start]
        if lead.strip() == "":
            indent = lead
    return f"{text[:pos]}{eol}{indent}{member}{comma}{text[pos:]}"
