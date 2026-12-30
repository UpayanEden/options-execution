# Phase 7 · Account dashboard

After Google sign-in, a PostgreSQL-backed account opens the Desk. The same account header links the native desk, account connectors, manual butterfly paper tickets and member screens. Desktop uses the supplied Full- screen layouts, with a combined account/strategy selector on mobile. The tabular IBM Plex Sans font and its open font license are bundled locally.

The dashboard reads account ledger positions, intended orders, risk limits, fill P&L and runner activity. Paper and Live totals are separate. An empty ledger shows unavailable P&L. Members can save stock selections and settings, start or stop runners, submit covered backtests, compare results and deploy a saved version to a stopped paper instance. Published results include tables alongside charts. Risk controls include capital, loss, open count, minimum paper days and two-member approval. Stopping new live entries switches the account to Paper. Open positions keep their original mode. Members receive in-desk notifications of changes.

## Live eligibility

The gateway checks the server setting, position ownership/mode, instance approval, exclusion of V1, current broker session and account risk evidence. Admission additionally requires the selected strategies' individual paper histories. A broker session rejection must invalidate that session. Only the trusted reconciliation and handover process may attest V1 exclusivity and broker matching. The web form cannot supply these facts. The production transport and trusted live evidence producer are absent. A complete green confirmation screen in a real account requires that operational work first.

## Local packaging and checks

The build helper streams an explicit source-only TAR to the local Docker socket. Run `python3 ci/build_account_image.py`. This keeps the Git directory, credentials, trading history and unrelated workspace files outside the build context on legacy and current Docker builders. Configure DESK_DATABASE_URL with a restricted web identity, migrate a dedicated database, and set the standard Google/session configuration before using the new server entry point. No production Compose or V1 service changes are needed for these source branches.

The integration tests use the PostgreSQL launcher from Phase 2. Install the test-only requirements in ci/desk-browser-requirements.txt and a local Chrome executable. Chromium communicates over a local pipe. Playwright intercepts every request and sends it to the real Flask application with synthetic authenticated sessions. Browser journeys cover creating a paper instance, starting and stopping it, missing option data, locked Live admission, switching new orders to Paper and empty order history at 1280 and 390 pixels. Offline server tests cover cross-account requests, read-only permissions, CSRF, stale revisions, server lockout and immutable position mode. The two-member database approval path uses only synthetic records.

`DESK_TEST_PYTHONPATH=/home/upayan/.local/lib/python3.10/site-packages /tmp/desk-pg-dev/bin/python ci/run_postgres_tests.py --tb=line` reported **48 passed in 38.11s**. PostgreSQL restore verified across 33 tables. The four-suite offline launcher reported 35 engine, 502 V1, 29 legacy dashboard and five research tests passed.
