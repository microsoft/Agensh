# Normalize and cap board gists, rejecting update summaries and suggestions without evidence.
# The check is a deterministic one of the note's text: nothing a note claims is verified.

from __future__ import annotations

from typing import Dict, Tuple

from shared_lessons import (
    VALID_TYPES,
    content_cap,
    parse_summary_field,
)

_INVALID_EVIDENCE_PHRASES = (
    "tbd",
    "pending",
    "not verified",
    "unverified",
    "should work",
    "should pass",
    "looks right",
    "looks correct",
    "seems to work",
    "to be verified",
    "will verify",
    "n/a",
)

def _is_invalid_evidence(content: str) -> bool:
    ev = parse_summary_field(content, "evidence")
    if ev is None:
        return True
    norm = ev.strip().lower()
    if not norm:
        return True
    for p in _INVALID_EVIDENCE_PHRASES:
        if norm == p:
            return True
        if norm.startswith(p):
            tail = norm[len(p):]
            if not tail or not tail[0].isalpha():
                return True
    return False

def verify_note(note: Dict[str, str], cut: bool = False) -> Tuple[Dict[str, str] | None, str]:
    """The note as the board stores it, or None and why it is not taken. A note longer than its type holds is
    refused, with its length and the limit, so that its author shortens it knowingly: stored cut, it would
    say something else than was written (a statement without its condition, a summary without its evidence).
    With `cut` (the harness's own notes) it is stored up to the limit instead."""
    kind = str(note.get("type", "")).strip().upper()
    content = str(note.get("content", "")).strip()
    if kind not in VALID_TYPES or not content:
        return None, "ok:0/1"
    cap = content_cap(kind)
    if len(content) > cap and not cut:
        return None, (f"too long: {len(content)} characters, and a {kind} holds {cap}. Shorten it and write it "
                      "again; what does not fit goes in `detail`")
    # Check the text that will actually be stored.
    content = content[:cap]
    if kind == "UPDATE_SUMMARY" and _is_invalid_evidence(content):
        return None, "ok:0/1,us_invalid_ev=1"
    if kind == "SUGGESTION" and _is_invalid_evidence(content):
        return None, "ok:0/1,sg_invalid_ev=1"
    return {"type": kind, "content": content}, "ok:1/1"
