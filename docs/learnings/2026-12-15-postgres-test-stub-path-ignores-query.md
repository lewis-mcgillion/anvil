---
trigger: "New Postgres-only tests failed in CI with DID NOT RAISE because a fake transport matched path.endswith(\"events:batch\"), but the SDK appends ?project_id=... to the batch path, so the injected outage never fired."
lesson: "When a test stub intercepts SDK requests, match on the path the SDK really sends (use batch_path from sdk/python/anvil/_transport.py or strip the query string) and assert the stub fired at least once, because Postgres tests skip locally and only CI would show a stub that never matches."
evidence:
  - https://github.com/lewis-mcgillion/anvil/issues/273
occurrences: 1
---
