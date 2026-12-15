# Review backlog, 2026-12-15

`issues.txt` holds 67 ranked tickets from a full review of the repository at commit
`ef039f4`. Each block is a title line, a label line, then the body in the factory template
with an `## Evidence` section. Blocks are separated by a line of `=====`.

The review session could read issues but not create them, so nothing has been filed.
To file them in ranked order:

```bash
python3 planning/review-2026-12-15/file_issues.py --dry-run
```

```bash
python3 planning/review-2026-12-15/file_issues.py
```

The first three tickets carry the `factory` label and start the factory when created.
The rest carry `review-backlog`; two also carry `needs-owner` because they touch
`.github/` or `scripts/verify.sh`. No `state:*` label is set.
