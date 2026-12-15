# Review backlog, 2026-12-15

`issues.txt` holds 67 ranked tickets from a full review of the repository at commit
`ef039f4`. Each block is a title line, a label line, then the body in the factory template
with an `## Evidence` section. Blocks are separated by a line of `=====`.

All 67 were filed on 2026-12-15 as issues #270 to #337 (#324 is an unrelated pull
request). `filed.json` maps each title to its issue number, URL and labels.
`file_issues.py` is the script that filed them; it skips any title already in `filed.json`.

The first three tickets carry the `factory` label and start the factory when created.
The rest carry `review-backlog`; two also carry `needs-owner` because they touch
`.github/` or `scripts/verify.sh`. No `state:*` label is set.
