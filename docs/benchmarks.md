# Measured limits

One run of [`scripts/bench.py`](../scripts/bench.py) on the build machine: a 4 vCPU Linux VM with
7 GB of RAM and Python 3.12, SQLite in WAL mode on the VM's local disk. Command:

```bash
uv run python scripts/bench.py --port 18765
```

Measurements 1 to 3 run against a private server (`dispatch serve` with a temporary database, the
reaper every 0.25 s and the default SSE poll interval of 0.5 s); the client processes run on the
same machine. Measurement 4 runs in-process. These are single-run numbers, not averages over runs;
treat them as orders of magnitude.

## 1. Claim latency under concurrency

Each process claims its own share of distinct tasks as fast as it can (HTTP round trip, including
the write transaction and JSON encoding).

| Concurrent processes | Claims | p50 ms | p95 ms | p99 ms | max ms | Claims/s |
|---:|---:|---:|---:|---:|---:|---:|
| 1 | 100 | 9.3 | 15.0 | 21.4 | 31.4 | 98 |
| 4 | 400 | 14.4 | 41.9 | 91.3 | 149.6 | 197 |
| 16 | 1,600 | 25.0 | 250.3 | 854.4 | 1,960.2 | 171 |

Throughput levels off at about 200 claims per second: every claim is a serialized SQLite write
transaction, served by one uvicorn process. With 16 processes the median stays at 25 ms but the
tail grows to almost 2 s, which is queueing for the single writer. That is far above the load the
original tool saw (about 1,900 tasks in nine weeks), and it is the limit to keep in mind before
pointing hundreds of agents at one board.

## 2. Reaper delay

50 leases of 1 s; the delay is the time between a lease's deadline and the `lease_expired` event
the reaper wrote.

| p50 | p95 | max |
|---:|---:|---:|
| 152 ms | 259 ms | 276 ms |

The delay is bounded by the reaper interval (0.25 s here, 2 s by default) plus one transaction.
Correctness does not depend on it: any request that touches an expired lease records the expiry
itself.

## 3. SSE lag

100 tasks created 20 ms apart while a client listens on `/events/stream`; the lag is from each
event's commit timestamp to its arrival at the client.

| p50 | p95 | max |
|---:|---:|---:|
| 252 ms | 471 ms | 500 ms |

The stream polls the log, so the lag is about half the poll interval on average and at most one
interval (0.5 s by default, `sse_poll_interval` in the settings).

## 4. Task-detail read time as the log grows

One task with a growing number of events (notes); median of 15 reads each.

| Events on the task | Detail (newest 100 events) | Full history |
|---:|---:|---:|
| 1,000 | 2.3 ms | 18.5 ms |
| 10,000 | 2.9 ms | 190.3 ms |
| 50,000 | 7.0 ms | 968.4 ms |

The bounded detail view (the default for `GET /api/tasks/{id}`) stays in single-digit
milliseconds; reading the whole history grows linearly, which is why history is paginated.
