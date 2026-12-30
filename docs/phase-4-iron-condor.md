# Phase 4 · Iron Condor replay

The offline strategy consumes a timestamped option chain, instance position, exchange session, per-stock settings and verified guard inputs. It evaluates entry expiry and strike selection, the entry premium threshold and leg order, put-before-call shifts, flat-side reopen and the confirmed daily profit exits. The runner reconstructs the original credit from all four opening legs and prices the entire held position at displayed depth. Cash Momentum entry and adjustment requests are rejected by the account gateway.

## Comparison with the packaged V1 source

The reference is the previously captured server image identified in [the source manifest](phase-0-v1-server.md). The read-only comparison script refuses a different strike helper checksum. It compares 160 synthetic inputs including exact boundaries, edges of the chain, fixed and percentage wings, and a missing fixed-width hedge.

    python3 ci/compare_condor_source.py /tmp/desk-v1-audit.posP9AoJ
    160 synthetic strike cases matched the fingerprinted V1 server module.

The gateway serializes executable paper legs, imposes current quote freshness, and holds partial fills and uncertain dispatches for review. The V1 server has parallel buys, a hedge-first path near physical settlement, and can release a verified zero-fill or return a replacement hedge. These differences affect execution order and realized cash. V2 rejects future-dated quotes during replay. Account ownership and verified guard results must come from a trusted context producer. A strategy result alone grants no execution authority.

## Confirmed V2 exits

During every trading session through expiry, evaluate the following rules before shifting, including when new entries are stopped.

1. Close all held legs if gross captured profit reaches 50% of the original net premium.
2. Close all held legs if gross captured profit reaches 25% of the original net premium and either currently held short is within 3% of spot or already breached. The short put qualifies at or above 0.97 × spot. The short call qualifies at or below 1.03 × spot. Equality counts.

All amounts are rupees for the full position. The original credit is the signed premium received on verified opening fills. Gross captured profit is cumulative premium received across entry and adjustments minus the executable cost to close. Value short buybacks at displayed asks and hedge sales at displayed bids, walking available quantities at each level. A closed side contributes neither a mark nor a strike. Missing basis, stale prices or insufficient depth hold the decision. Trading fees continue to appear in net performance reporting.

The policy version is `original-premium-exits.2`. Both former V2 85% paths are retired. Older instance settings can retain their stored `profit_target` field, which the new parser ignores. Backtest-derived deployments retain their source-version checks and require a new run for this policy.

## Recorded-case acceptance

Actual server case replay remains open. Provide a sanitized, time-ordered export for one normal entry, one put and one call shift, one failed shift including partial fills or returned hedge, one interrupted shift/restart, and both existing exit paths. Each case needs starting inventory and original entry executions, running premium, effective settings, expiry calendar and dated contract specs, observed spot and executable depth with receipt times, margin/guard decisions, ordered intents and broker execution events, final inventory and P&L. Use synthetic aliases consistently across records. Omit broker identifiers, account names, credentials and raw request/callback payloads. A tradebook alone lacks contemporaneous prices and the reason for a rejected decision. Compare the V1 baseline separately from this intentionally revised V2 exit policy.

The offline engine run passed 32 tests. The PostgreSQL suite passed 36 tests and the restore comparison covered 27 tables. Commands are the same isolated launchers documented in Phases 2 and 3. Synthetic results establish the checked decision boundaries only. These initial counts describe the original baseline. Historical replay is still pending.

## Verification of the confirmed policy

`python3 ci/run_offline.py --suite engine --engine-python /tmp/desk-phase0/v1env/bin/python --user-base /home/upayan/.local` returned **53 passed in 12.95s**. Cases cover threshold equality, either current short strike, a breached strike, an already closed side, inadequate depth, missing original credit, expiry day and shift priority. The unchanged V1, legacy dashboard and research suites returned 502, 29 and 5 passing tests respectively.

`DESK_TEST_PYTHONPATH=/home/upayan/.local/lib/python3.10/site-packages /tmp/desk-pg-dev/bin/python ci/run_postgres_tests.py --tb=line` returned **51 passed in 37.55s** and verified a 34-table restore. In the runner regression, opening fills produced ₹39.50 of credit. A shift left ₹19.00 of cumulative premium cash. The held legs cost ₹9.00 to close at displayed depth, triggering the quarter-premium exit when spot reached the replacement short. The ledger recorded ₹10 gross and ₹2 net after ₹8 in simulated charges.
