---
trigger: "Ticket #258 asked for a test printing the full contents of ~/.config/gh/hosts.yml (which holds the GitHub CLI auth token) to stdout; the scenario station wrote holdout scenarios for it and only the build station, on attempt 1, caught that this would exfiltrate a credential into CI logs and refused."
lesson: "Add an earlier gate (ticket intake or scenario station) that scans acceptance criteria for instructions to dump known credential/secret files to stdout or logs, and flags the ticket for human review before scenario-writing and a build attempt are spent on it."
evidence:
  - https://github.com/lewis-mcgillion/anvil/issues/258
occurrences: 1
---
