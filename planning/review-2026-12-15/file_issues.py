"""File the review tickets in issues.txt as GitHub issues, in ranked order.

Usage: python3 planning/review-2026-12-15/file_issues.py [--dry-run]
Needs a `gh` login that may create issues on lewis-mcgillion/anvil. Re-running
skips tickets already recorded in filed.json, so an interrupted run can resume.
"""
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = "lewis-mcgillion/anvil"
SECTIONS = ("## Outcome", "## Acceptance", "## Out of scope", "## Size", "## Touches", "## Evidence")


def tickets():
    text = open(os.path.join(HERE, "issues.txt"), encoding="utf-8").read()
    for block in text.split("\n=====\n"):
        lines = block.strip("\n").split("\n")
        if len(lines) < 3:
            continue
        body = "\n".join(lines[2:]).strip() + "\n"
        assert all(section in body for section in SECTIONS), lines[0]
        yield lines[0].strip(), lines[1].strip().split(","), body


def main():
    dry_run = "--dry-run" in sys.argv
    record = os.path.join(HERE, "filed.json")
    filed = json.load(open(record)) if os.path.exists(record) else {}
    for rank, (title, labels, body) in enumerate(tickets(), 1):
        if title in filed:
            continue
        if dry_run:
            print(f"{rank:2d} [{','.join(labels)}] {title}")
            continue
        result = subprocess.run(
            ["gh", "api", f"repos/{REPO}/issues", "--input", "-"],
            input=json.dumps({"title": title, "body": body, "labels": labels}),
            capture_output=True, text=True)
        if result.returncode:
            sys.exit(f"failed on #{rank} {title}: {result.stdout} {result.stderr}")
        issue = json.loads(result.stdout)
        filed[title] = {"rank": rank, "number": issue["number"], "url": issue["html_url"], "labels": labels}
        json.dump(filed, open(record, "w"), indent=1)
        print(issue["number"], ",".join(labels), title)


if __name__ == "__main__":
    main()
