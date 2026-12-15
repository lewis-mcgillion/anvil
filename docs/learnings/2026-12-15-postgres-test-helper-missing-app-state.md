---
trigger: "The build passed locally because Postgres tests skip without ANVIL_TEST_DATABASE_URL, but the new api_get test helper set app.state.engine without app.state.cursor_secret, so CI failed with 503 instead of 404 and cost a second build attempt."
lesson: "When you add a helper to a Postgres-only test file, copy the full app.state setup (engine and cursor_secret) from an existing helper such as server/tests/test_postgres_integration.py:438, because these tests skip locally and only CI will show a missing field."
evidence:
  - https://github.com/lewis-mcgillion/anvil/issues/272
occurrences: 1
---
