---
trigger: "Three builds on #276 each reported success locally, then CI went red on the Postgres-only tests (test_postgres_capture.py), which skip without ANVIL_TEST_DATABASE_URL, until a human fixed it against a real PostgreSQL."
lesson: "When a ticket touches a Postgres-only test file (such as server/tests/test_postgres_capture.py), run those tests against a real PostgreSQL by setting ANVIL_TEST_DATABASE_URL before you push, and treat \"skipped\" as \"not verified\"."
evidence:
  - https://github.com/lewis-mcgillion/anvil/issues/276
occurrences: 1
---
