---
trigger: "The first build attempt failed in 1s with no work done because the station's --json-schema carried a $schema URI (\"https://json-schema.org/draft/2020-12/schema\") that the CLI could not resolve, so a second build was needed."
lesson: "Keep the structured-output schemas that stations pass to the CLI free of a remote $schema reference, or the validator can't resolve it and the run dies before the model starts."
evidence:
  - https://github.com/lewis-mcgillion/anvil/issues/254
occurrences: 1
---
