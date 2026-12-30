# Phase 2 · Accounts and PostgreSQL

The account-backed Flask application uses a PostgreSQL runtime identity with row-level security. Set `DESK_DATABASE_URL` for the dashboard and a separate `DESK_JOURNAL_URL` for the collector. The SQL migration resides in `dashboard_v2/migrations/001_accounts.sql`. Provision a dedicated empty database, apply the schema with psql, and grant the web login only membership of `desk_runtime` and the collector login only membership of `desk_journal`. Neither login should own the schema or have superuser, role creation or RLS bypass privileges. The PostgreSQL Python driver is the only new dashboard dependency. Existing SQLite access requires an explicit `BROKER_DB` selection.

Each request derives its database identity from the verified, allowlisted Google session. The same membership function gates account routes and table policies. Members share one account record. Full members invite allowlisted Google emails. A recipient accepts from the Accounts page within 48 hours. Invitations are bound to the verified recipient and consumed once. An outsider can also join after a browser-bound, single-use Kite exchange proves the same broker identity. Typing an account identifier starts verification and confers no access. Existing read-only memberships retain their role. Renewal shows the last actor/time and requires confirmation for a still-valid session. Broker credentials and sessions stay encrypted. Per-account changes and actor/time are recorded transactionally. The legacy runner order-control socket is write-disabled in this mode.

## Migrating an existing workspace

Use a copy of the V2 SQLite source and a new PostgreSQL target. The dry run creates a new private backup, checks SQLite integrity and inventories its schema. An apply creates a fresh backup and imports the data in one PostgreSQL transaction. Set `DESK_MIGRATION_URL` through the environment.

```sh
python dashboard_v2/migrate_workspace.py SOURCE.sqlite REVIEW.sqlite
python dashboard_v2/migrate_workspace.py SOURCE.sqlite APPLY.sqlite --apply
```

Account connectors, strategy selections and revisions, assignments, fills, order snapshots, outstanding session deliveries, paper tickets and marks retain their data. The importer compares complete mapped rows, including ciphertext, plus signed quantities, cash flow and paper amounts by account and date. Conflicting workspace accounts, unsupported columns, orphan records and nonempty targets block the import before publication. Duplicate reports use ordinal account references rather than broker identities. Legacy browser login challenges remain only in the backup and must be reinitiated. Imported records start sealed with no inferred member permissions. Verified sign-in or an accepted invitation establishes access.

Run `python ci/run_postgres_tests.py` from a provisioned environment containing the dashboard dependencies, pytest, libseccomp and PostgreSQL server/client binaries. The harness starts a disposable private Unix-socket-only cluster, blocks IPv4 and IPv6 creation before importing the app, uses a non-superuser web role and runs a fake Kite exchange. It tests account routes, invitations, shared reads/writes, revision conflicts, actor attribution, migration conflicts, backup restoration and numeric totals. Production source counts and configuration have not been examined or migrated.

## Rehearsal results

`DESK_TEST_PYTHONPATH=/home/upayan/.local/lib/python3.10/site-packages /tmp/desk-pg-dev/bin/python ci/run_postgres_tests.py --tb=line` returned **7 passed**. The migration test restored a PostgreSQL dump into a second database, verified two fills with ₹160 aggregate gross realized cash, and found zero inferred memberships. The SQLite backup restored independently. A duplicate across two synthetic workspaces produced a conflict report without client identifiers.

The Phase 1 offline launcher ran all available working-tree suites. Engine **17 passed**, V1 **502 passed**, legacy dashboard **29 passed**, research **5 passed**. The PostgreSQL account app and its native views are included in this phase branch. No production data or legacy broker fixtures are included.
