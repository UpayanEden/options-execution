# Phase 5 · Paper strategy runners

Start the local paper supervisor with an engine database identity that can assume desk_gateway. The supervisor reads one account feed for all enabled instances and gives each instance its own operating-system process. Only the account's local paper book is writable by the execution adapter.

    python -m engine_v2.run_instances --account DEMO01 --feed /tmp/desk-market.json --paper-book /tmp/desk-paper.sqlite

The trusted feed producer publishes the JSON file by atomic replacement. Required root fields are at (timezone-aware ISO time), trading_day, available (decimal rupees) and symbols. Each symbol supplies spot, spot_at, required basket margin, units, guards_verified, pre_expiry, blocked_sides and contracts. Contracts include key, kind, expiry, strike, lot, freeze, tick, bid, ask, bid_size, ask_size and at. A quote snapshot must be at most ten seconds old. The [read-only WebSocket bridge](read-only-market-feed.md) publishes this format, invalidates rejected sessions and notifies account members. A trusted producer of complete V1-equivalent margin and strategy guards is still required for new entries. The supervisor starts only paper Iron Condor instances with saved stock selections. The strategy reads position quantities and credits from verified fills.

PostgreSQL time governs lease acquisition, heartbeat and expiry. Account locking serializes ownership changes and gateway dispatch. The gateway checks ownership on queued decisions and again before sending a leg. A new lease must reconcile before a fresh entry. Stop suspends entries. The supervisor keeps the child when it owns open inventory. An unresolved send or mismatch is held for review. A substitute worker must wait until the old lease expires.

`DESK_TEST_PYTHONPATH=/home/upayan/.local/lib/python3.10/site-packages /tmp/desk-pg-dev/bin/python ci/run_postgres_tests.py --tb=line`

    40 passed in 12.82s
    PostgreSQL restore verified across 29 populated or empty tables.

The tests kill one actual child process, verify its sibling PID and heartbeat lease fencing, reject a second lease owner, and run a synthetic entry followed by a four-leg shift after Stop.
