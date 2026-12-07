"""A tiny, dependency-free tool set used by the demo and the docs.

The store is deliberately trivial (a dict behind a lock). It exists so the
runtime can be demonstrated end to end without a database, a network call or
any credential. Real projects replace these with their own tools.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any

from ..types import VerificationResult
from .base import ToolSpec


@dataclass
class NotesStore:
    """Session-scoped notes. One store instance = one application's data."""

    _data: dict[str, dict[str, Any]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _seq: int = 0

    def add(self, session_id: str, title: str, body: str) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            note_id = f"note-{self._seq}"
            row = {"id": note_id, "session_id": session_id, "title": title, "body": body}
            self._data[note_id] = row
            return dict(row)

    def get(self, note_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._data.get(note_id)
            return None if row is None else dict(row)

    def list(self, session_id: str, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = [dict(r) for r in self._data.values() if r["session_id"] == session_id]
        return rows[:limit]

    def count(self, session_id: str) -> int:
        with self._lock:
            return sum(1 for r in self._data.values() if r["session_id"] == session_id)


def _verify_note(store: NotesStore):
    def verifier(arguments: dict[str, Any], output: dict[str, Any]) -> VerificationResult:
        note_id = output.get("id")
        if not isinstance(note_id, str):
            return VerificationResult(False, "notes.add", "handler returned no note id")
        row = store.get(note_id)
        if row is None:
            return VerificationResult(False, "notes.add", f"note {note_id} is not in the store")
        matches = row.get("title") == arguments.get("title") and row.get("body") == arguments.get("body")
        return VerificationResult(
            matches,
            "notes.add",
            "re-read the persisted row" if matches else "persisted row does not match the request",
            evidence={"note_id": note_id, "title": row.get("title")},
        )

    return verifier


def builtin_tools(store: NotesStore | None = None) -> list[ToolSpec]:
    """The built-in notes tools, bound to ``store``.

    With no store argument - the form the docs use to sketch a runtime - a
    fresh private ``NotesStore`` is created for the returned tools. Pass a
    store explicitly when you need to read the notes back yourself.
    """
    if store is None:
        store = NotesStore()

    def add_note(arguments: dict[str, Any]) -> dict[str, Any]:
        row = store.add(
            session_id=arguments["session_id"],
            title=arguments["title"],
            body=arguments.get("body", ""),
        )
        return {"id": row["id"], "title": row["title"]}

    def list_notes(arguments: dict[str, Any]) -> dict[str, Any]:
        rows = store.list(arguments["session_id"], arguments.get("limit", 20))
        return {"count": len(rows), "notes": rows}

    def count_notes(arguments: dict[str, Any]) -> dict[str, Any]:
        return {"session_id": arguments["session_id"], "count": store.count(arguments["session_id"])}

    return [
        ToolSpec(
            name="notes.add",
            description="Persist a note for this session. Write tool; verified by re-reading the store.",
            input_schema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string", "maxLength": 128},
                    "title": {"type": "string", "maxLength": 200},
                    "body": {"type": "string", "maxLength": 4000, "default": ""},
                },
                "required": ["session_id", "title"],
                "additionalProperties": False,
            },
            handler=add_note,
            side_effects=True,
            verifier=_verify_note(store),
            tags=("notes", "write"),
            session_scoped=True,
        ),
        ToolSpec(
            name="notes.list",
            description="List the notes stored for this session.",
            input_schema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string", "maxLength": 128},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                },
                "required": ["session_id"],
                "additionalProperties": False,
            },
            handler=list_notes,
            tags=("notes", "read"),
            session_scoped=True,
        ),
        ToolSpec(
            name="notes.count",
            description="Count the notes stored for this session.",
            input_schema={
                "type": "object",
                "properties": {"session_id": {"type": "string", "maxLength": 128}},
                "required": ["session_id"],
                "additionalProperties": False,
            },
            handler=count_notes,
            tags=("notes", "read"),
            session_scoped=True,
        ),
    ]
