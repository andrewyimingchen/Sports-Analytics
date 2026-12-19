---
name: verify-cache-single-flight
description: "Model-check the locking in Cache.get_or_fetch (src/nba_insights/store/cache.py) with TLA+/TLC: single-flight across threads and processes, no redundant refetch, no unlocked fallback outside a real deadlock, no hang. Use when a change touches get_or_fetch, _get_valid, _key_lock, _process_lock, _poll_lock, DEADLOCK_POLL_SECONDS, _lock_fd, _lock_offset or put, adds a fetcher that calls get_or_fetch (nesting), or changes how many processes/threads share the cache file."
---

# Verify cache single-flight

`Cache.get_or_fetch` promises that a cache miss reaches stats.nba.com (or
Kalshi, Polymarket, Basketball-Reference, the NBA injury PDFs) **once**,
even when several uvicorn workers, their FastAPI thread pools, Streamlit and
the systemd pipeline/markets jobs all miss the same key at the same moment.
Breaking it means duplicate upstream requests (rate limits, bans from
scraped sites) or a request thread that hangs forever. Tests reach only a
few interleavings; `formal/cache/` checks every interleaving of a bounded
model with TLC.

## Does my change touch the verified code?

Covered code, all in `src/nba_insights/store/cache.py`:

| Code | Model (`formal/cache/CacheSingleFlight.tla`) |
| --- | --- |
| `get_or_fetch` first `_get_valid` | `Check` |
| `with self._key_lock(key)` (threading.Lock per key) | `TLock`, `TUnlock` |
| `_process_lock`: `fcntl.lockf(LOCK_EX)` on `_lock_offset(key)` | `PLockGrant`, `PLockBlock` |
| `_process_lock`: `EDEADLK` branch, `_poll_lock` (`LOCK_NB` until free) | `PLockDeadlock`, `PLockGrant` from `"poll"` |
| `DEADLOCK_POLL_SECONDS` runs out → fetch unlocked | `PollGiveUp` |
| second `_get_valid` under both locks | `Recheck` |
| `fetcher()` start / return + `self.put` / raise + stale | `FetchBegin`, `FetchOk`, `FetchFail` |
| a fetcher calling `get_or_fetch` for another key | `NestCall` (allowed pairs: `Nest`) |
| `fcntl.lockf(LOCK_UN)` | `PUnlock` |
| `_lock_fd` (one fd per process, never closed) | locks are owned per process (`owner`) |
| TTL / `EMPTY_TTL` expiry, `fetched_after` | `Expire` |

If your diff touches any row, or adds a fetcher in
`src/nba_insights/ingest/client.py` (or anywhere) that calls another
`NBAClient` cached method or `cache.get_or_fetch` from inside its fetcher,
run the check. Changes to serialization, `_load`, legacy migration, schema,
or WAL setup are not covered and need no run.

**Sync commit: `bf94a33`.** The model was last confirmed to describe
`cache.py` at this commit. Run `git diff bf94a33 -- src/nba_insights/store/cache.py`;
if it shows locking changes, re-read the diff against the table above
before trusting a pass.

## Run it

```bash
scripts/verify-cache-model.sh
```

Needs Java 11+. First run downloads TLC v1.7.4 (`tla2tools.jar`,
SHA-256 pinned in the script) to `~/.cache/possession-lab/`. Takes about
10 seconds. Exit 0 means:

- `PASS main.cfg` and `PASS cross-process-cycle.cfg`: the required properties hold.
- `FINDING ...` for each known finding below: still reproduces as recorded.

`scripts/verify-cache-model.sh main.cfg` prints TLC's raw output for one config.

## What is checked

- **SingleFlight**: two fetches of one key never run at once, unless one
  is an `EDEADLK` fallback (the duplicate request the code accepts on purpose).
- **NoRedundantFetch**: a locked fetch never starts while an entry put
  under the lock is valid. A waiter that slept on the lock reuses the
  winner's put.
- **NoFallback** (`main.cfg`, `no-false-fallback.cfg`): no frame fetches
  without the process lock unless the system is truly deadlocked. A false
  `EDEADLK` (the kernel's per-process deadlock graph) waits for the lock.
- **No hang**: TLC's deadlock check. Every reachable state either has a
  next step or is `Finished` (every call has returned).

Bounds: 2 processes × 2 threads (`main.cfg`, `no-false-fallback.cfg`) or
2 × 1 with fetchers that nest in both orders (`cross-process-cycle.cfg`), 2 keys, nesting at most
one level deep, 1–2 top-level calls per thread, fetches that may succeed or
fail, entries that may expire at any moment. `main.cfg` also lets the kernel
miss real deadlocks (`KernelMayMiss = TRUE`).

Assumptions (not checked): keys hash to distinct lock bytes; the cache file
is on a local POSIX filesystem (on Windows, `fcntl` is absent and only the
thread lock exists); SQLite reads and writes are atomic; a process never
closes `_lock_fd`'s descriptor; the kernel checks for deadlock only when a
lock request would block; `DEADLOCK_POLL_SECONDS` (30 s) outlasts any fetch
that can still finish, so `PollGiveUp` fires only when no thread can move
(a fetch slower than that, e.g. upstream timeouts plus retries, can still
cause one duplicate request). Not modeled: `Cache.__init__`'s `_INIT_LOCK_KEY`
lock, payload formats, `fetched_after` beyond "entry becomes invalid".

## Known findings (expected to fail; the script checks they still do)

Fixed: a false `EDEADLK` from two multithreaded workers used to make
`cache.py` fetch without the process lock (a duplicate upstream request).
`_poll_lock` now waits for the lock instead; `no-false-fallback.cfg` and
`tests/test_cache_concurrency.py::test_false_edeadlk_from_threaded_workers_does_not_duplicate_a_fetch`
guard it.


1. **Colliding lock bytes break single-flight** (`finding-offset-collision.cfg`,
   fails `SingleFlight`). If two keys share a `_lock_offset` byte (about 1 in
   2³¹ per pair), one thread's `LOCK_UN` releases the byte for its whole
   process while another thread of that process is still fetching the other
   key, and a second process then fetches that key too.
2. **Nesting in both orders inside one process hangs**
   (`finding-same-process-cycle.cfg`, deadlock). Thread 1 fetches `a` whose
   fetcher needs `b`; thread 2 fetches `b` whose fetcher needs `a`. Each
   waits forever on the other's `threading.Lock`; the kernel cannot see
   thread locks, so no `EDEADLK` rescues them. No production fetcher nests
   today, so this is latent: never add fetchers that nest in opposite
   orders.

## Reading a result

Read every TLC result with the pstack `/statechart` skill: it turns an
invariant violation into its shortest path in plain words, and draws the
state chart when the check passes.

When a required config fails, decide which it is:

- **Real bug**: every step of the trace is something the code can do: map
  each action name back through the table above and check the code line
  allows it in that order. Report it as a sequence of code steps
  ("worker 2 thread 1 passes the recheck at cache.py:242 before…"). Do not
  weaken an invariant or a bound to make it pass, and do not change product
  code unless asked.
- **Modeling error**: a step in the trace is impossible in the code (wrong
  guard, a step split that the code does atomically, a missing
  `UNCHANGED`). Fix the model so it matches the code, then rerun.

A `CHANGED` line means a known finding no longer reproduces or fails
differently: the code fixed or moved it. Confirm with the code, then update
Known findings above, the expected pattern in `scripts/verify-cache-model.sh`,
or delete the finding's `.cfg`.

## Updating the model for an intended change

1. Mirror the code change in `CacheSingleFlight.tla`: one TLA+ action per
   indivisible code step, guard = the condition the code checks, and keep the
   `cache.py:NNN` comments in the header and actions current.
2. If the change adds a nesting relation, add it to `MC.tla` and a config.
3. Run `scripts/verify-cache-model.sh`; read results as above.
4. Prove the check can still fail: temporarily break the property in the
   model (e.g. make `Recheck` always go to `"fetch"` → `NoRedundantFetch`
   must fail; drop `tholder[p][k] = None` from `TLock` → `SingleFlight`
   must fail; send `PLockDeadlock` straight to an unlocked `"recheck"` →
   `NoFallback` must fail), see it fail, and revert.
5. Update the coverage table and move the **sync commit** forward to the
   commit you confirmed, only after confirming the model describes
   `cache.py` at that commit.

For drift after changes that skipped this check, use `/maintain-formal-verification-skill`.
