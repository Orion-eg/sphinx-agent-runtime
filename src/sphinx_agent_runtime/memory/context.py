"""Session-scoped memory and context assembly.

Two rules are enforced here rather than hoped for:

* every read and write is keyed by ``session_id``, so one session can never
  see another's turns;
* recall is scored (token overlap, recency) and bounded by ``max_chars`` so a
  context block cannot grow without limit.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone

_TOKEN = re.compile(r"[\w\u0600-\u06FF]+", re.UNICODE)


def _tokens(text: str) -> set[str]:
    return {t.lower() for t in _TOKEN.findall(text or "") if len(t) > 2}


@dataclass
class MemoryItem:
    session_id: str
    role: str
    content: str
    at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def score(self, query_tokens: set[str]) -> float:
        overlap = len(_tokens(self.content) & query_tokens)
        age_s = max((datetime.now(timezone.utc) - self.at).total_seconds(), 0.0)
        recency = 1.0 / (1.0 + age_s / 3600.0)
        return overlap * 2.0 + recency


class SessionMemory:
    def __init__(self) -> None:
        self._items: dict[str, list[MemoryItem]] = {}
        self._lock = threading.Lock()

    def add(self, session_id: str, role: str, content: str) -> MemoryItem:
        if not session_id:
            raise ValueError("session_id is required")
        item = MemoryItem(session_id=session_id, role=role, content=content)
        with self._lock:
            self._items.setdefault(session_id, []).append(item)
        return item

    def history(self, session_id: str, limit: int = 20) -> list[MemoryItem]:
        with self._lock:
            return list(self._items.get(session_id, []))[-limit:]

    def recall(self, session_id: str, query: str, *, k: int = 5, max_chars: int = 1500) -> list[MemoryItem]:
        query_tokens = _tokens(query)
        with self._lock:
            items = list(self._items.get(session_id, []))
        if query_tokens:
            # A query only recalls what it actually shares words with: recency
            # alone must never drag an unrelated turn into the context.
            items = [i for i in items if _tokens(i.content) & query_tokens]
        ranked = sorted(items, key=lambda i: i.score(query_tokens), reverse=True)
        picked: list[MemoryItem] = []
        used = 0
        for item in ranked:
            if len(picked) >= k or used >= max_chars:
                break
            picked.append(item)
            used += len(item.content)
        return picked

    def context_block(self, session_id: str, query: str, *, k: int = 5) -> str:
        items = self.recall(session_id, query, k=k)
        if not items:
            return ""
        lines = [f"- ({i.role}) {i.content}" for i in items]
        return "Relevant context from this session:\n" + "\n".join(lines)

    def clear(self, session_id: str) -> None:
        with self._lock:
            self._items.pop(session_id, None)
