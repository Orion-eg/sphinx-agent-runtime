"""Adapter for any OpenAI-compatible chat-completions endpoint.

Works unchanged against Groq, OpenRouter, Together, Fireworks, DeepSeek,
vLLM, Ollama (``/v1``), LM Studio and the OpenAI API itself: they differ in
host, model names and key, not in wire format. Only the standard library is
used, and redirects are refused so a misconfigured base URL cannot silently
post a bearer token somewhere else.
"""

from __future__ import annotations

import contextlib
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from ..errors import ProviderAuthError, ProviderResponseError, ProviderTransientError
from .base import Completion, ProviderRequest, classify_status

_MAX_BODY = 2_000_000


class _TotalDeadlineExceeded(Exception):
    """The response did not complete within the call's total deadline."""


def _rearm_socket_timeout(resp: Any, seconds: float) -> None:
    """Best effort: shrink the underlying socket's timeout to ``seconds``.

    urllib's timeout applies per socket operation, so without re-arming, a
    server that drips one chunk per just-under-the-timeout interval can keep
    a call alive forever. The socket is reached through the response's raw
    stream; if the object shape differs (a wrapped response), the caller's
    between-chunk deadline checks still bound a dribbling server, and a
    fully silent one is bounded by the timeout passed to ``open()``.
    """
    sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
    if sock is not None:
        with contextlib.suppress(Exception):
            sock.settimeout(max(0.001, seconds))


@dataclass
class OpenAICompatibleProvider:
    name: str
    base_url: str
    api_key: str | None = None
    model: str = "gpt-4o-mini"
    extra_headers: dict[str, str] | None = None

    def __post_init__(self) -> None:
        scheme = urlsplit(self.base_url).scheme
        if scheme not in ("http", "https"):
            raise ProviderResponseError(f"{self.name}: base_url must be http(s), got {scheme!r}")

    def _payload(self, request: ProviderRequest) -> dict[str, object]:
        payload: dict[str, object] = {
            "model": self.model,
            "messages": [m.as_dict() for m in request.messages],
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
        }
        if request.json_mode:
            payload["response_format"] = {"type": "json_object"}
        return payload

    def complete(self, request: ProviderRequest) -> Completion:
        url = self.base_url.rstrip("/") + "/chat/completions"
        scheme = urllib.parse.urlsplit(url).scheme.lower()
        if scheme not in ("http", "https"):
            # A configured base_url is not a trusted scheme: refuse file:, ftp:
            # and anything else urllib would happily open.
            raise ProviderAuthError(f"unsupported provider URL scheme: {scheme or '(none)'}")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "sphinx-agent-runtime/0.1",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if self.extra_headers:
            headers.update(self.extra_headers)

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args: object, **kwargs: object) -> None:  # noqa: ARG002
                return None

        req = urllib.request.Request(  # noqa: S310 - scheme checked above
            url,
            data=json.dumps(self._payload(request), ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        started = time.monotonic()
        # request.timeout_s is a TOTAL deadline for the whole call, not a
        # per-socket-operation timeout: the initial wait is bounded by the
        # remaining time, and the body is read by _read_within_deadline,
        # which re-arms the socket timeout and checks the deadline between
        # chunks. A slow-drip, silent or mid-response-stalled server is cut
        # at the deadline (previously a drip held a timeout_s=1.0 call open
        # for over 4 seconds, and could have held it indefinitely).
        deadline = started + request.timeout_s
        try:
            with urllib.request.build_opener(_NoRedirect).open(
                req, timeout=max(0.001, deadline - time.monotonic())
            ) as resp:
                raw = self._read_within_deadline(resp, deadline)
        except _TotalDeadlineExceeded:
            raise ProviderTransientError(
                f"{self.name}: response exceeded the total deadline of {request.timeout_s:g}s"
            ) from None
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = self._read_within_deadline(exc, deadline, limit=200_000).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001 - body is best effort
                body = ""
            raise classify_status(exc.code, body) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise ProviderTransientError(f"{self.name}: network error or timeout") from None
        elapsed_ms = int((time.monotonic() - started) * 1000)

        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ProviderResponseError(f"{self.name}: provider returned invalid JSON") from None
        if not isinstance(data, dict):
            raise ProviderResponseError(f"{self.name}: provider response must be a JSON object")
        if data.get("error") and not data.get("choices"):
            blob = json.dumps(data)[:400].lower()
            if "quota" in blob or "credit" in blob:
                raise classify_status(402, blob)
            if "rate" in blob or "capacity" in blob:
                raise classify_status(429, blob)
            raise ProviderResponseError(f"{self.name}: provider error: {blob[:200]}")

        choices = data.get("choices") or []
        if not choices or not isinstance(choices, list):
            raise ProviderResponseError(f"{self.name}: no choices in response")
        message = choices[0].get("message") or {}
        text = message.get("content") or ""
        if not isinstance(text, str) or not text.strip():
            raise ProviderResponseError(f"{self.name}: empty completion")
        usage = data.get("usage") or {}
        return Completion(
            text=text,
            provider=self.name,
            model=str(data.get("model") or self.model),
            usage={k: int(v) for k, v in usage.items() if isinstance(v, int)},
            raw={"elapsed_ms": elapsed_ms},
        )

    @staticmethod
    def _read_within_deadline(resp: Any, deadline: float, *, limit: int = _MAX_BODY) -> bytes:
        """Read a response body under a total deadline.

        Before every chunk the socket timeout is re-armed to the remaining
        time and the deadline is checked, so no single wait - and no chain
        of small waits - can stretch the call past ``deadline``. Reads at
        most ``limit`` bytes, exactly like the single ``read(limit)`` this
        replaces. Raises ``_TotalDeadlineExceeded`` when the deadline
        passes with the body incomplete.
        """
        chunks: list[bytes] = []
        total = 0
        read1 = getattr(resp, "read1", None)
        while total <= limit:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _TotalDeadlineExceeded
            _rearm_socket_timeout(resp, remaining)
            chunk = read1(65536) if read1 is not None else resp.read(65536)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        return b"".join(chunks)[:limit]
