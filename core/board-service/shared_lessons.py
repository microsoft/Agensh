# Maintain the recent shared-context view: typed notes, the claims that stand,
# summary status, folding of notes that say the same, and prompt/lifecycle rendering.
# Complete history is retained separately in the task's database by main.py.

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

VALID_TYPES = ("FACT", "OBSERVED", "FAIL", "CLAIM", "UPDATE_SUMMARY", "SUGGESTION", "ONBOARD", "RETIRE")
# The type of the row that says a note is gone: not one a note can have.
DELETED = "DELETED"
MAX_CONTENT_CHARS = 100
MAX_UPDATE_SUMMARY_CHARS = 300
# A suggested improvement in an area owned by others.
MAX_SUGGESTION_CHARS = 300
MAX_BOARD_ENTRIES = 2000


def content_cap(type: str) -> int:
    if type == "UPDATE_SUMMARY":
        return MAX_UPDATE_SUMMARY_CHARS
    if type == "SUGGESTION":
        return MAX_SUGGESTION_CHARS
    return MAX_CONTENT_CHARS


_NONE_TOKENS = ("(none)", "none", "-", "—")


def parse_summary_field(content: str, field_name: str) -> Optional[str]:
    """A field of a note written as fields (`files= | idea= | evidence=`, `change= | evidence=`)."""
    prefix = field_name.lower() + "="
    for part in str(content or "").split("|"):
        s = part.strip()
        if s.lower().startswith(prefix):
            return s[len(prefix):].strip()
    return None


class SharedLessonsError(ValueError):
    pass

class SharedLessons:


    def __init__(self, task_id: str, editable: bool = False):
        self.task_id = task_id
        # Whether the agents can change and delete notes: each is then shown with its label, by which they do.
        self.editable = editable
        self._entries: List[Dict[str, Any]] = []
        self._lock = asyncio.Lock()
        self._start_time = time.time()
        self._render_counts: Dict[Tuple, int] = {}
        # A slot of the team (a thread) is held by one agent after another: a replacement in the same run,
        # and the workers of every later run of the task. Which holder a note is of is counted here: it
        # goes up when a holder comes (ONBOARD) or leaves (RETIRE), and for every slot when a run begins.
        self._holders: Dict[Any, int] = {}
        self._runs = 0

    async def note(self, thread_id: int, type: str, content: str,
                   delegation_id: Optional[int] = None,
                   ttl_seconds: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """Put a note in the recent view (prepare, then admit)."""
        entry = self.prepare(thread_id, type, content, delegation_id, ttl_seconds)
        if entry is not None:
            await self.admit(entry)
        return entry

    def prepare(self, thread_id: int, type: str, content: str,
                delegation_id: Optional[int] = None,
                ttl_seconds: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """A note checked and stamped, not yet in the view (None for one that says nothing). The service records
        it before it admits it, so that a note the history could not take changes nothing of the view."""
        if type not in VALID_TYPES:
            raise SharedLessonsError(
                f"invalid type {type!r}; must be one of {VALID_TYPES}"
            )
        content = (content or "").strip()
        if not content:
            raise SharedLessonsError("content is empty after strip()")
        if content.lower() in _NONE_TOKENS:
            return None
        type_cap = content_cap(type)
        if len(content) > type_cap:
            raise SharedLessonsError(
                f"content too long for {type}: {len(content)} > {type_cap} chars"
            )
        now_ts = time.time()
        expires_at: Optional[float] = None
        if type == "CLAIM" and ttl_seconds is not None:
            expires_at = now_ts + max(0.0, float(ttl_seconds))
        return {
            "ts": now_ts,
            "thread_id": thread_id,
            "type": type,
            "content": content,
            "delegation_id": (delegation_id if delegation_id is not None else None),
            "_expires_at": expires_at,
        }

    async def admit(self, entry: Dict[str, Any]) -> None:
        async with self._lock:
            self._admit(entry)

    def new_run(self) -> None:
        """A run of the task begins here: what is written from now on is no holder's of an earlier run."""
        self._runs += 1

    def _admit(self, entry: Dict[str, Any]) -> None:
        # A work label links an author's revisions of a summary and subsequent failures. Notes without one
        # are not linked: each UPDATE_SUMMARY stands, and a FAIL invalidates none. The author is the agent
        # that holds the slot, not the slot: a note of the worker that takes a retired one's place, or of
        # a later run of the task, neither replaces nor invalidates what an earlier holder wrote under
        # the same label (models choose short ones: `tests`, `docs`).
        type = entry["type"]
        content = entry["content"]
        norm_delegation = entry.get("delegation_id")
        norm_thread = entry["thread_id"]
        if type == "ONBOARD":
            self._holders[norm_thread] = self._holders.get(norm_thread, 0) + 1
        holder = entry["_holder"] = (self._runs, self._holders.get(norm_thread, 0))
        if type == "RETIRE":
            self._holders[norm_thread] = self._holders.get(norm_thread, 0) + 1
        if norm_delegation is None:
            self._append(entry)
            return
        if type == "UPDATE_SUMMARY":
            fail_count = self._delegation_fail_count(
                self._entries, norm_thread, norm_delegation, holder
            )
            if fail_count:
                entry["_local_fail_count"] = fail_count
        if type == "FAIL":
            # A local counterexample invalidates that author's latest matching summary.
            fail_count = self._delegation_fail_count(
                self._entries, norm_thread, norm_delegation, holder
            ) + 1
            for e in reversed(self._entries):
                if (
                    e.get("type") == "UPDATE_SUMMARY"
                    and e.get("thread_id") == norm_thread
                    and e.get("delegation_id") == norm_delegation
                    and e.get("_holder") == holder
                ):
                    e["_invalidated_by_fail"] = content[:MAX_CONTENT_CHARS]
                    e["_local_fail_count"] = fail_count
                    break
        if type == "UPDATE_SUMMARY":
            existing_idx: Optional[int] = None
            for i in range(len(self._entries) - 1, -1, -1):
                e = self._entries[i]
                if (
                    e.get("type") == "UPDATE_SUMMARY"
                    and e.get("thread_id") == norm_thread
                    and e.get("delegation_id") == norm_delegation
                    and e.get("_holder") == holder
                ):
                    existing_idx = i
                    break
            if existing_idx is not None:
                # Replace the recent candidate while preserving its initial timestamp.
                previous = self._entries[existing_idx]
                entry["_first_ts"] = previous.get("_first_ts", previous.get("ts", entry["ts"]))
                entry["_last_ts"] = entry["ts"]
                self._entries[existing_idx] = entry
                return
        self._append(entry)

    async def change(self, old: Dict[str, Any], entry: Dict[str, Any]) -> None:
        async with self._lock:
            self._change(old, entry)

    def _change(self, old: Dict[str, Any], entry: Dict[str, Any]) -> None:
        """Put a changed note in the place of what it was, or take a deleted one out (an entry of the type
        DELETED, which stays for those who have read the note: news). `old` is the note as it was: its `number`,
        `thread_id`, `type` and who wrote it so (`by`)."""
        before = next((e for e in self._entries if e.get("_label") == f"G{old['number']}"), None)
        entry["_versions"] = [*(before or {}).get("_versions", ()), (old["number"], old["by"])]
        if entry["type"] == DELETED:
            entry["_was"] = f"{old['thread_id']}'s {old['type']}"
            self._entries = [e for e in self._entries if e is not before]
            self._append(entry)
        else:
            entry["_holder"] = before.get("_holder") if before else None
            if entry["type"] == "UPDATE_SUMMARY" and entry.get("delegation_id") is not None:
                # As a new summary does, it takes the place of its author's other one on the same work.
                self._entries = [e for e in self._entries if e is before or e.get("type") != "UPDATE_SUMMARY"
                                 or not self._same_work(e, entry)]
            if before is None:
                self._append(entry)
            else:
                self._entries = [entry if e is before else e for e in self._entries]
        if before is not None and before.get("delegation_id") is not None:
            self._relink(before)

    @staticmethod
    def _same_work(one: Dict[str, Any], other: Dict[str, Any]) -> bool:
        return all(one.get(field) == other.get(field) for field in ("thread_id", "delegation_id", "_holder"))

    def _relink(self, note: Dict[str, Any]) -> None:
        """What an author's FAILs say of their summary on the same work, after one of these was changed or deleted."""
        linked = [e for e in self._entries if self._same_work(e, note)]
        fails = [e for e in linked if e.get("type") == "FAIL"]
        for summary in linked:
            if summary.get("type") != "UPDATE_SUMMARY":
                continue
            written = summary.get("_changed_ts") or summary["ts"]
            later = [e["content"] for e in fails if e["ts"] >= written]
            summary["_local_fail_count"] = len(fails)
            summary["_invalidated_by_fail"] = later[-1] if later else None

    @staticmethod
    def news(viewer: Any, cursor: int, entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """What of `entries` is new to a viewer who has read the board up to `cursor`. A changed note names the
        version the viewer knows; that a note is deleted is told to those who know it, but for who deleted it."""
        out = []
        for e in entries:
            if int(str(e.get("_label") or "G0")[1:]) <= cursor:
                continue
            known = [number for number, by in e.get("_versions", ()) if number <= cursor or by == viewer]
            if e.get("type") == DELETED and (not known or e.get("thread_id") == viewer):
                continue
            out.append(dict(e, _instead_of=known[-1]) if known else e)
        return out

    def _append(self, entry: Dict[str, Any]) -> None:
        self._entries.append(entry)
        if len(self._entries) > MAX_BOARD_ENTRIES:
            # The oldest goes, but for a claim that still stands: however long ago it was made, its author is on it.
            now = time.time()
            del self._entries[next((number for number, one in enumerate(self._entries)
                                    if one.get("type") != "CLAIM" or self._is_expired_claim(one, now)), 0)]


    def release_claims(self, thread_id: Any, now_ts: Optional[float] = None, but: str = "") -> int:
        """End the claims of `thread_id` that stand, except the one labelled `but`: nobody is on what they name. How
        many there were. The notes stay in the history, as every note does."""
        now = time.time() if now_ts is None else now_ts
        released = 0
        for entry in self._entries:
            if (entry.get("type") == "CLAIM" and entry.get("thread_id") == thread_id and entry.get("_label") != but
                    and not self._is_expired_claim(entry, now)):
                entry["_expires_at"] = now - 0.001
                released += 1
        return released

    @staticmethod
    def _is_expired_claim(entry: Dict[str, Any], now_ts: Optional[float] = None) -> bool:
        if entry.get("type") != "CLAIM":
            return False
        exp = entry.get("_expires_at")
        if exp is None:
            return False
        return (now_ts if now_ts is not None else time.time()) > float(exp)


    @staticmethod
    def _dedupe_key(entry: Dict[str, Any]) -> Tuple:
        # Notes are folded when their text is the same to the letter: a blank may be what a quoted text is about. One
        # with a detail is not, whose label a reader needs to unfold it, nor one that is to say which note it takes
        # the place of.
        label = entry.get("_label") if entry.get("_has_detail") else None
        return (entry.get("type"), entry.get("content"), label, entry.get("_instead_of"))

    @staticmethod
    def _render_count_key(entry: Dict[str, Any]) -> Tuple:
        if entry.get("type") == "CLAIM":
            return (
                "CLAIM",
                entry.get("thread_id"),
                entry.get("delegation_id"),
                float(entry.get("_first_ts", entry.get("ts", 0.0))),
            )
        return SharedLessons._dedupe_key(entry)

    @staticmethod
    def _delegation_fail_count(
        entries: List[Dict[str, Any]],
        thread_id: int,
        delegation_id: Optional[int],
        holder: Any = None,
    ) -> int:
        return sum(
            1 for e in entries
            if e.get("type") == "FAIL"
            and e.get("thread_id") == thread_id
            and e.get("delegation_id") == delegation_id
            and e.get("_holder") == holder
        )

    @staticmethod
    def _summary_failure_count(entry: Dict[str, Any]) -> int:
        try:
            return max(0, int(entry.get("_local_fail_count", 0) or 0))
        except (TypeError, ValueError):
            return 0


    def _summary_status_values(self, entry: Dict[str, Any]) -> List[str]:
        """What happened to a summary since it was written: its author's later FAIL on the same work."""
        if entry.get("type") != "UPDATE_SUMMARY":
            return []
        status: List[str] = []
        if entry.get("_invalidated_by_fail"):
            status.append("invalidated")
        fail_count = self._summary_failure_count(entry)
        if fail_count:
            status.append(f"local_failures={fail_count}")
        return status

    def _summary_lifecycle_fields(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        if entry.get("type") != "UPDATE_SUMMARY":
            return {
                "summary_status": "",
                "local_failures": 0,
                "invalidated_by_fail": False,
                "invalidated_reason": "",
            }
        return {
            "summary_status": ",".join(self._summary_status_values(entry)),
            "local_failures": self._summary_failure_count(entry),
            "invalidated_by_fail": bool(entry.get("_invalidated_by_fail")),
            "invalidated_reason": str(entry.get("_invalidated_by_fail", "") or ""),
        }

    def _dedupe_entries(self, entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        # Combine durable findings; retain individual claims and summaries.
        non_claims = [e for e in entries
                      if e.get("type") not in ("CLAIM", "UPDATE_SUMMARY", "ONBOARD", "RETIRE")]
        claims_raw = [e for e in entries if e.get("type") == "CLAIM"]
        summaries_raw = [e for e in entries if e.get("type") == "UPDATE_SUMMARY"]
        lifecycle = [e for e in entries if e.get("type") in ("ONBOARD", "RETIRE")]
        deduped: List[Dict[str, Any]] = []
        index: Dict[Tuple, Dict[str, Any]] = {}
        for e in non_claims:
            key = self._dedupe_key(e)
            ts = float(e.get("ts", 0.0))
            if key in index:
                prior = index[key]
                prior["_dup"] = prior.get("_dup", 1) + 1
                prior["_labels"].append(e.get("_label"))
                prior["_last_ts"] = max(float(prior.get("_last_ts", prior.get("ts", 0.0))), ts)
                thread_ids = prior.setdefault("_thread_ids", [])
                tid = e.get("thread_id")
                if tid not in thread_ids:
                    thread_ids.append(tid)
                deleg_ids = prior.setdefault("_delegation_ids", [])
                did = e.get("delegation_id")
                if did not in deleg_ids:
                    deleg_ids.append(did)
            else:
                ee = dict(e)
                ee["_dup"] = 1
                ee["_labels"] = [e.get("_label")]
                ee["_first_ts"] = ts
                ee["_last_ts"] = ts
                ee["_thread_ids"] = [e.get("thread_id")]
                ee["_delegation_ids"] = [e.get("delegation_id")]
                index[key] = ee
                deduped.append(ee)

        # Notes are folded only when they say the same: two notes about one place are two findings, and the
        # later of them is often the one that corrects the earlier.
        final: List[Dict[str, Any]] = list(deduped)
        for e in claims_raw + summaries_raw + lifecycle:
            ee = dict(e)
            ts = float(e.get("ts", 0.0))
            ee.setdefault("_dup", 1)
            ee.setdefault("_first_ts", ts)
            ee.setdefault("_last_ts", ts)
            ee.setdefault("_thread_ids", [e.get("thread_id")])
            ee.setdefault("_delegation_ids", [e.get("delegation_id")])
            final.append(ee)
        return final


    def _select_entries(self, entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        # Expiry changes visibility, leaving the underlying admitted entries intact.
        now_ts = time.time()
        kept = [
            entry for entry in self._dedupe_entries(entries)
            if not self._is_expired_claim(entry, now_ts)
        ]
        kept.sort(key=lambda entry: entry["ts"])
        for entry in kept:
            key = self._render_count_key(entry)
            self._render_counts[key] = self._render_counts.get(key, 0) + 1
        return kept

    def _type_counts(self, entries: List[Dict[str, Any]]) -> Dict[str, int]:
        counts = {kind: 0 for kind in VALID_TYPES}
        for entry in entries:
            kind = entry.get("type")
            if kind in counts:
                counts[kind] += 1
        return counts


    async def read(self) -> List[Dict[str, Any]]:
        return self._select_entries(await self.read_all())

    async def read_all(self) -> List[Dict[str, Any]]:
        # Return the retained memory window; historical search reads the database directly.
        async with self._lock:
            return [e for e in self._entries if e.get("type") != DELETED]


    def format_entry_line(self, e: Dict[str, Any], now_ts: float | None = None) -> str:
        etype = e.get("type")
        head = f"{e['thread_id']}/{etype} {self._minutes(e['ts'])}"
        if etype == DELETED:
            return f"[{head}] G{e['_instead_of']}, {e['_was']}" + (f": {e['content']}" if e["content"] else "")
        if self.editable:
            head = " ".join(e.get("_labels") or [e["_label"]]) + " " + head
        if e.get("_changed_by"):
            head += f", changed by {e['_changed_by']} {self._minutes(e['_changed_ts'])}"
        if e.get("_instead_of"):
            head += f", in place of G{e['_instead_of']}"

        if etype == "UPDATE_SUMMARY":
            status = self._summary_status_values(e)
            status_suffix = f" [status={','.join(status)}]" if status else ""
            return f"[{head}] {e['content']}{status_suffix}"

        dup = e.get("_dup", 1)
        suffix = f" (x{dup})" if dup > 1 and etype != "CLAIM" else ""
        return f"[{head}] {e['content']}{suffix}"

    def _minutes(self, ts: float) -> str:
        return f"+{(ts - self._start_time) / 60.0:.1f}m"

    def format_for_prompt(self, entries: List[Dict[str, Any]], history: bool = False) -> str:
        """The notes under their headings. `history`: notes of the board's whole history (a search), which
        are as written then: a claim may stand no more, a summary have been replaced."""
        if not entries:
            return "(no shared lessons yet)"
        summaries = [e for e in entries if e.get("type") == "UPDATE_SUMMARY"]
        claims = [e for e in entries if e.get("type") == "CLAIM"]
        suggestions = [e for e in entries if e.get("type") == "SUGGESTION"]
        durable = [e for e in entries
                   if e.get("type") not in ("UPDATE_SUMMARY", "CLAIM", "SUGGESTION")]

        parts: List[str] = []
        if summaries:
            parts.append(
                "[Update summaries in the board's history — as written then; a later one may replace any of them]"
                if history else
                "[Update summaries — what peer threads say they finished; "
                "review BEFORE deciding to submit or to propose your own]"
            )
            for e in summaries:
                parts.append(self.format_entry_line(e))

        if claims:
            if summaries:
                parts.append("")
            parts.append("[Claims in the board's history — as made then; many stand no more]" if history else
                         "[Active claims — peer threads' current targets; pick a different angle if your plan duplicates theirs]")
            now_ts = time.time()
            for e in claims:
                parts.append(self.format_entry_line(e, now_ts))

        if suggestions:
            if summaries or claims:
                parts.append("")
            parts.append("[Suggestions — improvements peers propose for an area owned by others; "
                         "if one is for your area, adopt it or answer its author with why not]")
            for e in suggestions:
                parts.append(self.format_entry_line(e))

        if durable:
            if summaries or claims or suggestions:
                parts.append("")
                parts.append("[Shared lessons]")
            for e in durable:
                parts.append(self.format_entry_line(e))
        return "\n".join(parts)


    async def write_lifecycle_summary(self, out_path: Path) -> None:
        # Export usage and summary-status diagnostics; errors leave the service running.
        try:
            snap = await self.read_all()
            deduped = self._dedupe_entries(snap)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with out_path.open("w", encoding="utf-8") as f:
                for e in deduped:
                    key = self._render_count_key(e)
                    rc = int(self._render_counts.get(key, 0))
                    first_ts = float(e.get("_first_ts", e.get("ts", 0.0)))
                    last_ts = float(e.get("_last_ts", e.get("ts", 0.0)))
                    row = {
                        "kind": "entry",
                        "task_id": self.task_id,
                        "type": e.get("type"),
                        "content": e.get("content"),
                        "thread_id": e.get("thread_id"),
                        "delegation_id": e.get("delegation_id"),
                        "thread_ids": list(e.get("_thread_ids") or []),
                        "delegation_ids": list(e.get("_delegation_ids") or []),
                        "written_count": int(e.get("_dup", 1)),
                        "render_count": rc,
                        "first_rel_s": round(first_ts - self._start_time, 2),
                        "last_rel_s": round(last_ts - self._start_time, 2),
                    }
                    row.update(self._summary_lifecycle_fields(e))
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
                total_render = sum(int(v) for v in self._render_counts.values())
                ever_rendered = sum(
                    1 for k in self._render_counts
                    if int(self._render_counts.get(k, 0)) > 0
                )
                f.write(json.dumps({
                    "kind": "summary",
                    "task_id": self.task_id,
                    "stored_by_type": self._type_counts(snap),
                    "unique_by_type": self._type_counts(deduped),
                    "stored_total": len(snap),
                    "unique_total": len(deduped),
                    "ever_rendered": ever_rendered,
                    "total_render_count": total_render,
                }, ensure_ascii=False) + "\n")
        except Exception:
            pass
