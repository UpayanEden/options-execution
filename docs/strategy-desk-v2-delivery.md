# Strategy Desk V2 source and acceptance

The phase branches are cumulative. This branch includes the PostgreSQL web application, paper engine, research worker and offline rehearsal. The production handover requires explicit owner action and the outstanding evidence below.

| Phase | Source | Verified here |
| --- | --- | --- |
| 0 | [Server reference](phase-0-v1-server.md) | Installed server code fingerprinted and compared with local V1. |
| 1 | [Safety and recorder](phase-1-offline.md) | Network isolation and simulated recording-day coverage. |
| 2 | [Accounts and migration](phase-2-accounts.md) | Membership, shared edits, revision conflict, sealed imports, duplicate detection, independent backup restore. |
| 3 | [Paper order gateway](phase-3-trading.md) | Sixteen four-leg shift process-death cases, timeouts, fills, rejection and reviewed residual exit. |
| 4 | [Condor policy](phase-4-iron-condor.md) | Synthetic decisions and 160 source comparisons. Daily 50% and strike-proximity 25% exits are confirmed. Historical V1 cases remain outstanding. |
| 5 | [Runner processes](phase-5-runners.md) | Single lease owner, late decision fencing, isolated child restart and continued paper management after Stop. A shared read-only WebSocket bridge produces the snapshot file; its fake-stream and session-generation tests are documented below. |
| 6 | [Strategy lab](phase-6-lab.md) | Background job with an isolated research database, eight synthetic fills, dated costs and unseen data. Real option backtests need complete vendor/recorded observations. Cash Momentum is off. |
| 7 | [Account dashboard](phase-7-dashboard.md) | Authenticated desktop/mobile journeys, shared mode, missing data, paper lock and member approvals. Local account image built from a source-only archive. |
| 8 | [Daily comparison](phase-8-side-by-side.md) | Read-only paper ledger export and a synthetic V1/V2 difference report. The owner runs the ten-day observation. |
| 9 | [Handover and rollback](phase-9-handover.md) | Seven synthetic rollback boundaries, including a changed post-cutover book. |

## Entry points

- [Flask account dashboard](../dashboard_v2/app.py) and [account routes](../dashboard_v2/desk_console.py).
- [PostgreSQL migrations](../dashboard_v2/migrations) and [workspace importer](../dashboard_v2/migrate_workspace.py).
- [Paper gateway](../engine_v2/core/orders/gateway.py), [strategy](../engine_v2/strategies/iron_condor/policy.py), [runner supervisor](../engine_v2/run_instances.py) and [research worker](../engine_v2/backtest/jobs.py).
- [Local image builder](../ci/build_account_image.py), [offline test launcher](../ci/run_offline.py) and [PostgreSQL and browser tests](../ci/run_postgres_tests.py).

## Open acceptance items

The source branches support fake and paper execution. Real-order transport, verified live broker connectivity and the complete trusted V1-equivalent guard producer, V1 writer-fence attestation and a production position importer are outside the exercised path. The simulation cannot establish those properties. Complete these integrations and verified server-case parity before live adoption. The runner and backtest use the confirmed 50%/25% gross-profit exits before shifts. Cash Momentum stays disabled and Iron Butterfly retains its manual paper workflow. The actual workspace migration, real token renewal, ten trading days and production handover have not been performed. None of the offline tests forecasts profitability.

## Cumulative test evidence

`python3 ci/run_offline.py --engine-python /tmp/desk-phase0/v1env/bin/python --legacy-python /tmp/desk-phase0/v1env/bin/python --dashboard-python /tmp/dashboard-v2-test/bin/python --research-python /tmp/dashboard-v2-test/bin/python --user-base /home/upayan/.local` returned 47 engine, 502 V1, 29 legacy dashboard and five research tests passed. After adding the explicit rollback-failure regression, `python3 ci/run_offline.py --suite engine --engine-python /tmp/desk-phase0/v1env/bin/python --user-base /home/upayan/.local` returned **48 passed in 12.72s**.

`DESK_TEST_PYTHONPATH=/home/upayan/.local/lib/python3.10/site-packages /tmp/desk-pg-dev/bin/python ci/run_postgres_tests.py --tb=line` returned **49 passed in 37.58s** and verified a 33-table backup restore. This includes both browser sizes and the read-only comparison exporter. The V1 and legacy dashboard counts refer to the existing working-tree suites.

`python3 ci/build_account_image.py` successfully built the local image from a 94-file source archive. A read-only, network-disabled container loaded **37 dashboard routes** and reported **Server live trading disabled**.

The cumulative branch also includes the [shared WebSocket market input](read-only-market-feed.md). A real broker connection has not been opened. The real host still requires privately provisioned service identities, instrument/guard inputs, feed acceptance and operational testing.

With the market bridge included the four offline suites returned **49 engine, 502 V1, 29 legacy dashboard and 5 research tests passed**. The PostgreSQL/browser launcher returned **51 passed in 38.25s** and restored **34 tables**. The source-only web image also imported the stream module with container networking disabled.
