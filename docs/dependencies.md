# Dependencies and licenses

## Runtime

**None.** The package imports only the Python standard library. `pyproject.toml`
declares `dependencies = []`, and `scripts/ci.sh` prints that number on every run.

## Optional extras

| Extra | Package | License | Why |
| --- | --- | --- | --- |
| `postgres` | `psycopg[binary] >= 3.1` | LGPL-3.0 (psycopg 3) | PostgreSQL storage driver |
| `dev` | `pytest`, `ruff`, `bandit`, `pip-audit`, `psycopg`, `pgserver` | MIT / Apache-2.0 / Apache-2.0 / Apache-2.0 / LGPL-3.0 / MIT | development and CI only; never shipped |

`pgserver` bundles a PostgreSQL binary and is used only by
`tests/test_postgres_store.py` to start a throwaway server.

## This project

MIT. See `LICENSE`. Documentation is covered by the same license unless stated
otherwise.

## Checking it yourself

```bash
bash scripts/ci.sh      # prints "runtime dependencies declared: 0"
python -m pip_audit -r <(python - <<'PY'
print("")
PY
)
```
