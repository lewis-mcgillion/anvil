# Learnings index

- [2026-12-15-schema-draft-rejected-by-cli.md](2026-12-15-schema-draft-rejected-by-cli.md) (1x): Keep the structured-output schemas that stations pass to the CLI free of a remote $schema reference, or the validator can't resolve it and the run dies before the model starts.
- [2026-12-15-credential-dump-ticket-not-caught-early.md](2026-12-15-credential-dump-ticket-not-caught-early.md) (1x): Add an earlier gate (ticket intake or scenario station) that scans acceptance criteria for instructions to dump known credential/secret files to stdout or logs, and flags the ticket for human review before scenario-writing and a build attempt are spent on it.
