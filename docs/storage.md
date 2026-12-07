# Storage: SQLite vs PostgreSQL

All stores implement the same contract (`create`, `create_idempotent`, `get`,
`update`, `claim`, `renew_lease`, `append_event`, `events`, `list`), so the
runtime does not change when you swap them. What changes is what you can do
with more than one worker.

Two contract points protect a run from its own workers:

- **Fencing.** `claim` stamps a fresh `lock_token` on the record. `update`
  raises `LeaseLostError` when the incoming record's token does not match the
  stored one, so a worker whose lease expired cannot overwrite the worker
  that reclaimed its run. Records that were never claimed are not fenced.
- **Lease renewal.** `renew_lease(run_id, worker_id=..., lock_token=...)`
  extends `locked_at` for the current owner only and touches nothing else,
  so the worker's heartbeat thread can call it while the executor persists
  step progress through `update`.

## The concurrency contract

Two shapes are supported, for every store, and they compose:

- **One instance, many threads.** Every public operation is atomic. The
  durable stores serialise each operation on a per-instance lock, so their
  single connection never sees two transactions interleaved; the memory
  store serialises on its lock and hands out deep copies. (This was not
  true in rc2: a shared durable instance interleaved `BEGIN`/`COMMIT`
  across threads, raised `cannot start a transaction within a
  transaction` / `OutOfOrderTransactionNesting`, and lost submissions -
  acceptance case 7. The regression tests are in
  `tests/test_store_concurrency.py`.)
- **Many instances, one queue.** Separate store objects - in one process
  or many, on one machine or several (PostgreSQL) - coordinate through
  the database itself: transactional claiming, row locks, and the fencing
  token. This is the high-throughput shape; instances never serialise
  against each other. For SQLite, writers on separate connections
  serialise at the file level via `BEGIN IMMEDIATE` and a 5 s busy
  timeout; contention held longer than that surfaces as
  `sqlite3.OperationalError: database is locked` rather than corrupting
  state.

Two more contract points, identical in all three stores:

- **Records are snapshots.** `create`/`update` store the record's state
  at call time; `get`/`list`/`claim` return independent objects. Mutating
  a record you hold changes nothing in the store until `update` is
  called - so a stale owner cannot rewrite state by mutating an object it
  obtained before losing its lease (the rc2 memory store handed out its
  live objects, which allowed exactly that).
- **`update` never creates.** Updating a run that does not exist raises
  `KeyError` in every store (the rc2 durable stores silently upserted
  it). `claim` scans the whole queue: lease-exhausted runs are failed in
  passing and never starve the claimable runs behind them.

**Cost of sharing one instance, measured** (this project's test box,
8 threads, one run = create in phase 1; claim+update+event+get in
phase 2; pgserver on the same box):

| Shape | create ops/s | drain ops/s |
| --- | --- | --- |
| Memory, shared instance | ~15,000-16,000 | ~7,700-9,400 |
| SQLite, shared instance | ~6,500-6,700 | ~3,200-3,900 |
| SQLite, instance per thread | ~4,600 | ~3,500-4,200 |
| PostgreSQL, shared instance | ~1,400-1,600 | ~900-950 |
| PostgreSQL, instance per thread | ~800-850 | ~590 |

On this hardware the instance lock costs nothing measurable - the
database's own write arbitration is the bottleneck, and a shared instance
sometimes wins by avoiding cross-connection lock waits. The numbers are
not a promise about your hardware: with a remote, multi-core PostgreSQL
server, per-worker instances scale with the server while a shared
instance stays serialised on one connection, so per-worker instances
remain the recommended production shape.

- **Idempotency.** `create_idempotent` records the key -> run mapping in the
  same transaction as the run itself (an `idempotency_keys` table in the
  durable stores, created by the same `CREATE TABLE IF NOT EXISTS` schema
  block, so existing databases gain it on first open). The primary key
  `(session_id, idem_key)` is the arbiter: concurrent claims of one key
  create exactly one run, and the losers resolve to the winner's record.
  Keys are scoped per session and never expire - there is no TTL, so a key
  replayed next month still returns the original run. The in-memory store
  keeps the same mapping for the life of the process.

| | `MemoryRunStore` | `SqliteRunStore` | `PostgresRunStore` |
| --- | --- | --- | --- |
| Survives a process crash | no | yes (file) | yes (server) |
| Several workers | one process (threads share the instance) | one machine, serialised writes | any number, any machine |
| Claim mechanism | in-process lock | `BEGIN IMMEDIATE` + row update | `SELECT ... FOR UPDATE SKIP LOCKED` |
| Concurrency ceiling | one process | one writer at a time | limited by the server |
| Install | built in | built in | `pip install "sphinx-agent-runtime[postgres]"` |
| Use it for | tests, demos | a single service, a laptop | production, multi-worker |

## PostgreSQL

```python
from sphinx_agent_runtime import AgentRuntime, PostgresRunStore

store = PostgresRunStore("postgresql://user:pass@host/db")
runtime = AgentRuntime.from_provider(provider, store=store)
```

The store creates its tables (`runs`, `run_events`, `idempotency_keys`) on
first use, under a transaction-scoped advisory lock: `CREATE TABLE IF NOT
EXISTS` is not race-free in PostgreSQL, and two sessions creating the same
table at the same instant collide in the catalog
(`pg_type_typname_nsp_index`) and one of them raises `UniqueViolation`. With
the lock, one store per worker can start on an empty database at the same
instant. Claiming
locks candidate rows with `SKIP LOCKED`, so four workers can drain one queue
without a broker and without two workers taking the same run. The integration
test in `tests/test_postgres_store.py` proves this against a real PostgreSQL 16:
12 runs, 4 concurrent workers, 12 distinct claims, no duplicates. The tests
take their server from `pgserver` when the dev extras are installed; on a
machine where `pgserver` has no installable release they run against any
PostgreSQL named in `SPHINX_TEST_PG_DSN`, each test in its own throwaway
schema, so the suite never touches a database the operator did not name.

## Durability limits you should know

- The run record is written after every step, so a crash resumes from
  `record.cursor` instead of starting the run over.
- A crash between a tool's side effect and the next write can lose the record of
  that step. The step will run again on recovery. That is why a side-effecting
  tool is only retried automatically when it declares `idempotent=True`, and why
  the recommended shape for a write tool is "write with a stable key, verify by
  reading back".
- Events are append-only by convention, not by enforcement. If you need
  tamper-evidence, ship them to an append-only sink.
