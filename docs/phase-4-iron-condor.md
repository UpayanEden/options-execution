# Phase 4 · Iron Condor replay

The offline strategy consumes a timestamped option chain, instance position, exchange session, per-stock settings and verified guard inputs. It evaluates entry expiry and strike selection, the entry premium threshold and leg order, put-before-call shifts, flat-side reopen and the runner's pre-expiry profit exit. The separate equity exit helper prices the entire held quantity at executable depth. Original entry credit can be reconstructed from all four opening legs. Cash Momentum entry and adjustment requests are rejected by the account gateway.

## Comparison with the packaged V1 source

The reference is the previously captured server image identified in [the source manifest](phase-0-v1-server.md). The read-only comparison script refuses a different strike helper checksum. It compares 160 synthetic inputs including exact boundaries, edges of the chain, fixed and percentage wings, and a missing fixed-width hedge.

    python3 ci/compare_condor_source.py /tmp/desk-v1-audit.posP9AoJ
    160 synthetic strike cases matched the fingerprinted V1 server module.

The gateway serializes executable paper legs, imposes current quote freshness, and holds partial fills and uncertain dispatches for review. The V1 server has parallel buys, a hedge-first path near physical settlement, and can release a verified zero-fill or return a replacement hedge. These differences affect execution order and realized cash. The V1 equity worker tolerates exchange timestamps two seconds in the future. V2 excludes them also during replay. Equity worker eligibility, account ownership, and verified guard results must come from a trusted context producer. A strategy result alone grants no execution authority.

## Proposed exits requiring a decision

The review function compares the original filled credit to whole-position captured profit. A ₹1,000 original credit qualifies at ₹500, or at ₹250 with an eligible short at most 3% away. These thresholds are independent of the default V1 decision path. The remaining choices are gross versus after-fee cash, accounting for shift cash, which strike and distance denominator to use, and whether the new exits replace the runner and independent worker exits. No profitability estimate is available.

## Recorded-case acceptance

Actual server case replay remains open. Provide a sanitized, time-ordered export for one normal entry, one put and one call shift, one failed shift including partial fills or returned hedge, one interrupted shift/restart, and both existing exit paths. Each case needs starting inventory and original entry executions, running premium, effective settings, expiry calendar and dated contract specs, observed spot and executable depth with receipt times, margin/guard decisions, ordered intents and broker execution events, final inventory and P&L. Use synthetic aliases consistently across records. Omit broker identifiers, account names, credentials and raw request/callback payloads. A tradebook alone lacks contemporaneous prices and the reason for a rejected decision. Compare the original policy first and the proposed exits as a separate run.

The offline engine run passed 32 tests. The PostgreSQL suite passed 36 tests and the restore comparison covered 27 tables. Commands are the same isolated launchers documented in Phases 2 and 3. Synthetic results establish the checked decision boundaries only. Historical replay and adoption of the proposed exits remain pending.
