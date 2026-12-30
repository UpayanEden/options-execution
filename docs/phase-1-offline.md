# Phase 1 · Offline safety and option price recording

The V2 engine now has one order gateway. Its server-side `LIVE_TRADING_ENABLED` setting defaults to false. Submit, amend and cancel check the execution mode before looking up any order. The only accepted adapter is the in-memory fake. This phase has no live order transport. The production dashboard and V1 processes were outside the implementation.

## Run the recorder

The recorder accepts one session of read-only market data per invocation. It can consume a JSONL file, stdin or a deterministic synthetic day. It needs no broker credentials. For an isolated local simulation:

```sh
docker compose -f compose.recorder-offline.yaml run --build --rm recorder
```

The dedicated Compose project runs as a non-root user with no network, a read-only root filesystem and a separate recordings volume. With an existing read-only feed file, the equivalent native command is:

```sh
python -m engine_v2.record_prices --input session.jsonl --database /path/to/spool/prices.sqlite3
```

The output directory must already exist. Use `--input -` for a feed on stdin. The producer supplies the ordered session manifest, contract universe and stable event identities. Feed subscription and production deployment require a later authorized setup. This phase recorded synthetic data locally.

### Feed contract

| Record | Fields |
| --- | --- |
| First line, session header | `kind=session`, `version=1`, unique `session`, source identifier, dated instrument `master` version, offset-aware `open` and `close`, and expected `contracts`. One ID per contract and one distinct feed ID per header. |
| Contract | `id`, `exchange`, `underlying`, `type` (SPOT, PE or CE), integer `lot`, decimal-string `tick` and source `feed_id`. Options add ISO `expiry` and decimal-string `strike`. |
| Each event | Stable nonnegative integer `seq`, unique across this session's stream, `kind`, offset-aware exchange/event `timestamp` and original ingestion `received_at`. Preserve both times on replay. |
| Quote | Contract ID, decimal-string `bid`, `ask`, `last`, positive integer `bid_size` and `ask_size`. Optional ordered `bids` and `asks` contain price/size objects and must agree with the top of book. |
| Feed evidence | `connected`, `disconnected` or `heartbeat` are stream-wide. `subscribed` and `unsubscribed` name a contract. An explicit `end` at scheduled close marks the session ended. EOF without that event reports partial coverage through the latest observation. |

Each received event commits to the dedicated SQLite spool before the next line is requested. WAL and full synchronous commits protect an acknowledged prefix on process death. Replay deduplicates identical session/sequence events and rejects a changed payload or manifest. Late arrivals preserve original timestamps and are included when recalculating coverage. Source data and control events are retained. The recorder's private SQLite file is a local capture format. Shared application storage moves to PostgreSQL in Phase 2.

The report measures exchange-time quote gaps **strictly greater than 60 seconds** per expected instrument, including leading and trailing gaps. It reports contracts with zero observations even on short sessions. Control events can explain an overlapping gap. Explicit feed outages also appear separately, so late quotes cannot erase evidence of a disconnect. A heartbeat advances the observation horizon without refreshing any contract price. `session_complete` means the source declared session end. `coverage_complete` additionally requires observed quotes for every contract and no reportable gap or feed outage. Missing quotes are never interpolated.

## Offline regression tests

Run all four suites on a provisioned Linux host with `python ci/run_offline.py`. Repeat `--suite` to select suites or pass a suite-specific interpreter path. The launcher copies allowlisted source files and synthetic fixtures into disposable directories, removes inherited environment variables and installs a seccomp filter before pytest or application modules load. Parent and child processes cannot create sockets or connect. A Python audit hook also records attempted DNS, connection and URL calls even if application code catches the exception. Discovery excludes operational broker scripts.

The isolated CI image installs Linux libseccomp and the existing test libraries during image build. These are test-only dependencies. The recorder and gateway use Python's standard library. The cutoff fixture now stubs the NSE ban-list fetch and the long-running monitor, preserving the existing entry-window assertions. Before the fixture change, six otherwise-passing cutoff tests attempted DNS in their startup path. The guard blocked those attempts and returned a failed suite status.

For a **clean Git checkout**, build from the small CI context, then run the versioned suites:

```sh
docker build -f ci/Dockerfile.strategy-desk-tests -t desk-offline-tests ci
docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
  --tmpfs /tmp:rw,nosuid,nodev,mode=1777 -v "$PWD:/source:ro" \
  desk-offline-tests --suite engine --suite legacy
```

For a working directory containing private data, run the native launcher, which stages individual source files. This audit mounted only a sanitized source-only checkout when testing Docker. The launcher fails if a requested suite is missing. The previously untracked dashboard and research sources are available locally. They are absent from the published base.

## Acceptance evidence

| Command run | Result |
| --- | --- |
| `python3 ci/run_offline.py --engine-python /tmp/desk-phase0/v1env/bin/python --legacy-python /tmp/desk-phase0/v1env/bin/python --dashboard-python /tmp/dashboard-v2-test/bin/python --research-python /tmp/dashboard-v2-test/bin/python --user-base /home/upayan/.local` | Engine **17 passed**, V1 **502 passed**, dashboard **29 passed**, research **5 passed**. Exit code 0. |
| `docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges --tmpfs /tmp:rw,nosuid,nodev,mode=1777 -v /tmp/desk-phase1-ci.EcaLNOko/checkout:/source:ro strategy-desk-offline-tests:phase1 --suite engine --suite legacy` | Engine **17 passed**, committed legacy baseline **321 passed**. Exit code 0. The additional local V1 cases come from the pre-existing worktree. |
| `docker build --network=none -f engine_v2/Dockerfile.recorder -t strategy-desk-recorder:phase1 engine_v2` followed by two isolated container runs below | Both replays reported **1,120** quotes, four **180-second** contract gaps and one **120-second** feed outage. `cmp` found identical JSON reports. |
| Same CI image and isolation flags, using the sanitized full source mount and the default four suites | Engine **17 passed in 1.63s**, V1 **502 passed in 9.61s**, dashboard **29 passed in 5.10s**, research **5 passed in 2.40s**. Exit code 0. |
| Forced-process-exit test in `tests_v2/test_price_recorder.py` | Killed the writer between feed reads. SQLite integrity check returned `ok`, all nine consumed events survived and replay restored the full-day count. |

The two recorder invocations used the same isolated test volume:

```sh
docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
  --mount type=volume,src=strategy-desk-phase1-check-20261230,dst=/spool \
  strategy-desk-recorder:phase1 --simulate --database /spool/prices.sqlite3
```

The synthetic market session runs from 09:15 to 15:30 IST. A feed disconnect removes two minutes of quotes for all three instruments. A separate subscription loss removes two minutes for one call. Each affected contract therefore goes three minutes between valid quotes. Reported source time is UTC.

## Publication and phase boundary

The tested GitHub Actions definition is included as `ci/strategy-desk-offline.yml`. GitHub rejected publication under `.github/workflows/` because the configured OAuth credential lacks the **workflow** scope. No hosted Actions success is claimed. With workflow publication authorized, the definition belongs at `.github/workflows/strategy-desk-offline.yml`; it runs the versioned suites, verifies recorder replay and explicitly identifies any absent suite. A manually dispatched strict run can require all four source suites. The local and container test commands above work independently of hosted Actions.

The recorder has not captured a real exchange session. Disk capacity, live feed entitlement/universe and sustained throughput need verification before any production capture. The initial service prioritizes durable commits on each consumed event. No live orders, production deployments, database migrations or changes to V1 strategy rules were part of this phase.
