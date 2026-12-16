---
trigger: "The build station wrote correct code twice but stopped as blocked, because its sandbox could not run npm ci, run the tests, or write to .git, so a human had to step in each time."
lesson: "Before a build station starts, check that its sandbox can do what every ticket needs (install web dependencies, run scripts/verify.sh, commit to .git), because a missing capability costs a full build and a human round trip however correct the code is."
evidence:
  - https://github.com/lewis-mcgillion/anvil/issues/257
  - https://github.com/lewis-mcgillion/anvil/issues/263
  - https://github.com/lewis-mcgillion/anvil/issues/275
occurrences: 3
---
