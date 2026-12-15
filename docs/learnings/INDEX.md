# Learnings index

- [2026-12-15-station-sandbox-blocks-build.md](2026-12-15-station-sandbox-blocks-build.md) (1x): Before a build station starts, check that its sandbox can do what every ticket needs (install web dependencies, run scripts/verify.sh, commit to .git), because a missing capability costs a full build and a human round trip however correct the code is.
- [2026-12-15-schema-draft-rejected-by-cli.md](2026-12-15-schema-draft-rejected-by-cli.md) (1x): Keep the structured-output schemas that stations pass to the CLI free of a remote $schema reference, or the validator can't resolve it and the run dies before the model starts.
