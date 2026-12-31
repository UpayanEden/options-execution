# Kite execution handover candidate

The public dashboard and its account journal run separately from the execution worker. The existing supervisor CLI starts paper workers. A verified daily login in the dashboard supplies session credentials.

The candidate implements an account-bound Kite LIMIT gateway, mode-specific order recovery, and account-specific paper-day configuration. The worker accepts a provisioned live gateway factory alongside its paper gateway. An execution login must match the dedicated database principal, client, Kite application fingerprint and current session generation. A session rejection invalidates only the generation that the broker rejected. Installations keep the server live setting off by default.

KiteAccountGateway requires a verified NFO instrument master, the V1 validity policy for each operation and leg, an independent fresh basket-risk provider and execution-fee evidence. The provider must calculate margin for the actual proposed legs with live positions, enforce the applicable V1 guards and trading session, and timestamp its observation. The Kite adapter accepts confirmed individual fills with their fees. Supplying zero fees as a placeholder would corrupt the ledger. The production worker factory, verified risk/fee inputs, and feed and principal provisioning are outstanding.

Use the [handover checklist](phase-9-handover.md) for exclusive V1 shutdown, credential delivery, reconciliation and rollback. The requested zero-day waiver is an account setting. The migration preserves existing values and the ten-day default. Setting zero requires a full member, valid risk limits, Paper mode, and a matching revision. Static IP verification, V1 shutdown and broker reconciliation require separate evidence. The owner retains the final server enablement.

Kite requires the order server's registered static outbound IP. Confirm the actual outbound address and family in the developer console. [Zerodha static IP requirements](https://support.zerodha.com/category/trading-and-markets/general-kite/kite-api/articles/static-ip)

A broker acknowledgement identifies an order. Individual trade records confirm execution. A timeout triggers lookup by the saved tag, and a conflicting acknowledgement puts the position into operator review. [Kite orders and trades](https://kite.trade/docs/connect/v3/orders/)

## Offline verification on 31 December 2026

    python3 ci/run_offline.py --suite engine --engine-python /tmp/desk-phase0/v1env/bin/python --user-base /home/upayan/.local
    engine: 80 passed

    DESK_TEST_PYTHONPATH=/home/upayan/.local/lib/python3.10/site-packages /tmp/desk-pg-dev/bin/python ci/run_postgres_tests.py --tb=line
    60 passed
    PostgreSQL restore verified across 35 populated or empty tables.

The simulated broker accepted the first shift order and then raised a timeout. Recovery found the saved tag and completed the shift with one submission per leg. In a second case a conflicting broker acknowledgement stopped the shift for reconciliation after the first shift leg. The network-isolated simulation uses a fake client and a test-only admission stub. The server live setting stays off throughout the suite.
