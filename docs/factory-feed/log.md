# Factory feed log

Kept by the session that feeds the factory queue on `lewis-mcgillion/anvil`. One row per ticket, updated when its state changes. Times are UTC.

## Preconditions, 2026-12-21

- GitHub Actions ran no steps from 16 December until the repository was made public on 21 December. `verify` was then red on `main` for four causes, fixed together in #560 (merged 13:29 with an admin bypass, on the owner's instruction). CI on the merge commit `76defea`: 25 checks passed, 1 skipped by design.
- `FACTORY_ENABLED` could not be read from this session.
- The `lewis-factory` App last acted on a ticket on 16 December.

## Tickets

| Ticket | Promoted | Final state | Build attempts | Reported cost | Operator comments | Hours, first run to merge | Gate failures |
| --- | --- | --- | --- | --- | --- | --- | --- |
| #561 nested JSON in an archive gives 500 | 12-21 13:43 | not picked up yet | | | | | |
| #562 sealing RecursionError on long chains | 12-21 13:43 | not picked up yet | | | | | |
| #563 SDK keeps glued credential keys | 12-21 13:43 | not picked up yet | | | | | |

## Backlog, filed and verified, not promoted

| Ticket | Paths | Note |
| --- | --- | --- |
| #564 deletion fails past 1000 identifiers | `server/anvil_server/deletion.py` | needs Postgres to test |
| #565 deletion responses break OpenAPI | `api/openapi.yaml`, `routes.py` | contract change |
| #566 SDK keeps prefixed inline assignments | `sdk/python/anvil/_redaction.py` | same file as #563, so after it |
| #567 dropped connection exits 1 with a traceback | `server/anvil_server/cli.py` | |
| #568 CLI sends its token across redirects | `server/anvil_server/cli.py` | same functions as #567, so after it |
| #569 cancelled comparison reports `infrastructure: ok` | `server/anvil_server/comparisons.py` | needs Postgres to test |
| #570 judge `assess()` raises RecursionError | `server/anvil_server/divergence/judge.py` | |

## Daily summary

| Day | Merged by the factory | Needs-human | Total reported cost |
| --- | --- | --- | --- |
| 2026-12-21 | 0 | 0 | none reported |
