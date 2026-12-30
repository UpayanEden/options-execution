# Phase 8 · Daily comparison

During the observation period V1 retains sole live order authority. V2 uses Paper, a dedicated paper book and its separate gateway database. Record feed coverage, reference code/settings versions, trading session and actual executed quantities daily. Missing data produces an incomplete day. Do not count a market holiday or an unobserved session toward the minimum ten trading days.

1. After the IST close, prepare a sanitized V1 journal from the position store, trade/event journal, independent premium-exit worker evidence and final fill reconciliation. Never submit raw broker exports or login URLs. Use the Phase 4 recorded-case instructions for gaps and uncertain orders.
2. Export V2 using a read-only repeatable PostgreSQL snapshot. Provide the account and database connection through the environment. Set the coverage switch only after checking the source feed and observation interval.

       python -m engine_v2.export_paper_day --instance INSTANCE_UUID --day YYYY-MM-DD --version POLICY_VERSION --output paper-day.json --coverage-verified

3. Compare both independent inputs, keeping originals and the report private. The output path must be new.

       python -m engine_v2.daily_comparison --v1 v1-day.json --v2 paper-day.json --output comparison-day.json

One journal covers one strategy instance and one IST date. Its fields are date, mode, complete, strategy_version and actions. Each action supplies symbol, expiry, cycle (entry day/ordinal for that expiry), action (enter/adjust/exit), occurrence within that position and action type, at, state, sequence, realized and fees. Each ordered leg carries kind, strike, signed units and fill price, with null for unresolved price. Record realized gross and fees from that day's fills, including opening basis carried from previous days. Use null for unknown economics. Exclude account identities and broker order references.

The report lists missing actions, strike/quantity/order differences, fill price differences, state, fees, realized amounts and timestamp delays. A missing or ambiguous cycle requires review. Assign cycle ordinals consistently on both sides, especially with re-entry. Report V1 Live and V2 Paper totals independently and the paper-minus-live difference. Record current-policy and proposed-policy runs separately.

The standalone comparison of one synthetic close reported **1 comparison row(s); coverage complete**, with a **−₹2** daily difference. The isolated engine suite passed 37 tests. The PostgreSQL paper-ledger export test passed and restored 33 tables. Ten real trading days, actual V1 journals and real-money performance remain unverified.
