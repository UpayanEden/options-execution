# Phase 3 · Paper order gateway

The PostgreSQL gateway persists each group and leg before dispatch. Account-wide advisory locks serialize dispatch, recovery, risk checks and reviewed exits. The separate SQLite paper order book simulates the external broker acknowledgement boundary and refuses cross-account reuse. All fills use executable bid or ask and displayed size at the supplied observation time. Fees are zero in this transport until the dated backtest cost model is supplied.

## Recovery acceptance

The integration suite starts a real child process for each combination of four shift legs and four crash boundaries. Death after intent and before broker receipt yields a held position with an absent tag. Death after broker acceptance imports its confirmed fills. Repeated drain calls preserve the order count. Partial, cancelled, rejected, ambiguous or missing confirmations hold the position and block queued and fresh entries on the symbol. An operator can authorize a residual exit after terminal evidence and a fresh net comparison. An absent tag requires external review and cannot be released through that exit path.

The gateway sums signed fills across instances before comparing broker net positions. The ledger records actual filled units, timestamps, prices, fees and realized gross amounts. Planned prices do not book profit. Separate paper simulations exercise daily loss, reserved capital, open count, quote age, request budgets, freeze splits, lot sizes, protective leg coverage, and priority for exits.

## API limits and order policy

The database implements shared budgets of 10 placements per second, 400 per minute and 5,000 per IST day, and request budgets of one quote, three historical calls and ten other calls per second. The durable simulator uses LIMIT/IOC orders and accepts only LIMIT for DESK_ORDER_TYPE. IOC has no working order requiring amendment. A future live transport must share the order budget with amendments and cancellations and track the documented limit of 25 modifications per order. Market and stop-market API orders have a protection parameter. Live order handling and exchange-specific eligibility require review before handover. [Kite rate limits](https://kite.trade/docs/connect/v3/exceptions/#api-rate-limit) · [Kite order parameters](https://kite.trade/docs/connect/v3/orders/#regular-order-parameters)

## Verification

`DESK_TEST_PYTHONPATH=/home/upayan/.local/lib/python3.10/site-packages /tmp/desk-pg-dev/bin/python ci/run_postgres_tests.py --tb=line`

    35 passed in 17.95s
    PostgreSQL restore verified across 27 populated or empty tables.

The restore compares the complete synthetic row contents of every application table. The live adapter is absent. This branch contains engine components for subsequent runner integration.
