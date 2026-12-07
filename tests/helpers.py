"""Shared test helpers: a no-wait retry policy and plan builders."""

from __future__ import annotations

import json
import os
import uuid
from typing import Any
from urllib.parse import quote

from sphinx_agent_runtime import RetryPolicy

try:  # optional test dependency: a bundled PostgreSQL binary
    import pgserver
except ImportError:  # pragma: no cover
    pgserver = None

try:  # optional dependency: the PostgreSQL driver
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None


def fast_retry(max_attempts: int = 3) -> RetryPolicy:
    return RetryPolicy(max_attempts=max_attempts, base_delay_s=0.0, max_delay_s=0.0, sleep=lambda _s: None)


def plan_json(steps: list[dict[str, Any]], understanding: str = "test goal") -> str:
    return json.dumps({"understanding": understanding, "steps": steps})


def step(tool: str | None, arguments: dict[str, Any] | None = None, description: str = "do it") -> dict[str, Any]:
    return {"description": description, "tool": tool, "arguments": arguments or {}, "expects": "ok"}


# -- PostgreSQL for the store tests -----------------------------------------
#
# The store tests want a real PostgreSQL. ``pgserver`` provides one from a
# bundled binary, but it has no installable release for every platform (it
# could not be installed at all on the Ubuntu 26.04 / Python 3.14 acceptance
# box). ``pg_server`` therefore accepts a second route: an operator-started
# server named by ``SPHINX_TEST_PG_DSN``. The DSN is never guessed - it comes
# from the environment, so the suite can never touch a database the operator
# did not name - and each test gets its own throwaway schema inside it, so
# tests stay isolated from each other and from anything else in that cluster.


def pg_available() -> bool:
    """True when these tests can reach a real PostgreSQL by either route."""
    if psycopg is None:
        return False
    return pgserver is not None or bool(os.environ.get("SPHINX_TEST_PG_DSN", "").strip())


def pg_server(tmpdir: str):  # noqa: ANN201 - pgserver's own return type
    """A PostgreSQL for one test: ``pgserver``, or the DSN in SPHINX_TEST_PG_DSN."""
    dsn = os.environ.get("SPHINX_TEST_PG_DSN", "").strip()
    if dsn:
        return _ExternalServer(dsn)
    if pgserver is None:  # pragma: no cover - guarded by the skip conditions
        raise RuntimeError("no PostgreSQL: install the dev extras or set SPHINX_TEST_PG_DSN")
    return pgserver.get_server(tmpdir)


class _ExternalServer:
    """A private schema inside an operator-provided PostgreSQL cluster."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._schema = "sphinx_test_" + uuid.uuid4().hex[:12]
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(f'CREATE SCHEMA "{self._schema}"')
        if dsn.startswith(("postgres://", "postgresql://")):
            separator = "&" if "?" in dsn else "?"
            self._uri = dsn + separator + "options=" + quote(f"-csearch_path={self._schema}")
        else:
            self._uri = dsn + f" options=-csearch_path={self._schema}"

    def get_uri(self) -> str:
        return self._uri

    def cleanup(self) -> None:
        with psycopg.connect(self._dsn, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{self._schema}" CASCADE')
