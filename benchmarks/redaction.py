"""Capture-policy redaction: time `enforce` on a realistic ingest mix (#500).

The server applies the mandatory capture policy (`anvil_schema.capture_policy`)
to every event it ingests, and that pass is most of the time a full batch takes
(#492). This benchmark times `enforce` alone, in process, on batches of about
4 MB of events like the ones measured for #492, in five kinds:

- `message`: 10 KB chat messages of prose, lists and code;
- `tool_arguments`: JSON tool arguments carried in a string;
- `model_response`: model responses in markdown, with code blocks and YAML;
- `log_lines`: application logs with timestamps, `key=value` fields and URLs;
- `shell_command`: shell commands and scripts, `curl` and `export` included.

About one event in twenty holds a credential-shaped value, so the redacting
paths are timed too. The events are generated from a fixed seed, so every run
times the same batches. Run from the repository root:

    python benchmarks/redaction.py [--batches 20] [--repeats 3] [--output FILE]

It prints p50 and p95 of a batch's redaction time, and for each kind its
total time per batch. Nothing is asserted: the exit status is nonzero only when
the benchmark itself fails.
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk" / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from anvil_schema.capture_policy import enforce  # noqa: E402
from benchmarks.measurement import host, summary  # noqa: E402

BATCH_BYTES = 4_000_000
KINDS = ("message", "tool_arguments", "model_response", "log_lines", "shell_command")

WORDS = ("the agent asked search tool for recent results and model returned a summary of "
         "each source with brief quote link user wants to know whether deployment config "
         "should change before release window opens next week because latency regressed "
         "after cache was resized key value token budget password reset flow docs page").split()
NAMES = ("user_id", "query", "limit", "path", "branch", "region", "timeout", "retries",
         "cursor", "sort_key", "max_tokens", "tokenizer", "status", "content", "url")
HOSTS = ("api.example.com", "internal.svc.local", "db.example.org:5432", "cdn.example.net")
FAKE_SECRETS = (
    "password: hunter2hunter2", "api_key=sk-ABCDEFGHIJKLMNOPQRSTUVWX", "Authorization: Bearer abcdefgh12345678",
    "token: 'c2VjcmV0dmFsdWUx'", "AKIA" "ABCDEFGHIJKLMNOP", '"client_secret": "s3cr3tv4lue"',
    "postgres://app:Pa55word99@db.example.org/app", "curl -u admin:pa55word https://h/",
    "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ012345",
)


def _sentence(rng: random.Random, words: int) -> str:
    text = " ".join(rng.choice(WORDS) for _ in range(words))
    return text[:1].upper() + text[1:] + rng.choice((".", ".", ".", "?", ":", "!"))


def _secret(rng: random.Random) -> str:
    return rng.choice(FAKE_SECRETS) if rng.random() < 0.05 else ""


def message(rng: random.Random) -> dict:
    parts: list[str] = []
    while sum(map(len, parts)) < 10_000:
        roll = rng.random()
        if roll < 0.6:
            parts.append(" ".join(_sentence(rng, rng.randint(6, 24)) for _ in range(rng.randint(2, 6))))
        elif roll < 0.8:
            parts.append("\n".join(f"- {_sentence(rng, rng.randint(3, 10))}" for _ in range(4)))
        else:
            parts.append("```python\n" + "\n".join(
                f"{rng.choice(NAMES)} = {rng.choice(('fetch', 'load', 'parse'))}"
                f"({rng.choice(NAMES)}={rng.randint(0, 999)}, \"{rng.choice(WORDS)}\")"
                for _ in range(6)) + "\n```")
    if secret := _secret(rng):
        parts.insert(rng.randrange(len(parts)), secret)
    return {"role": rng.choice(("user", "assistant")), "content": "\n\n".join(parts)}


def tool_arguments(rng: random.Random) -> dict:
    arguments = {name: rng.choice((rng.randint(0, 10_000), _sentence(rng, rng.randint(2, 12)),
                                   f"https://{rng.choice(HOSTS)}/v1/{rng.choice(WORDS)}?page={rng.randint(1, 9)}",
                                   [rng.choice(WORDS) for _ in range(5)]))
                 for name in rng.sample(NAMES, rng.randint(3, 8))}
    arguments["filters"] = [{"field": rng.choice(NAMES), "op": "eq", "value": _sentence(rng, 3)}
                            for _ in range(rng.randint(5, 40))]
    if secret := _secret(rng):
        arguments["note"] = secret
    return {"tool": rng.choice(("search", "http_request", "sql_query", "read_file")),
            "arguments": json.dumps(arguments)}


def model_response(rng: random.Random) -> dict:
    parts = [f"## {_sentence(rng, 4)}"]
    for _ in range(rng.randint(4, 14)):
        roll = rng.random()
        if roll < 0.5:
            parts.append(" ".join(_sentence(rng, rng.randint(8, 20)) for _ in range(3)))
        elif roll < 0.7:
            parts.append("```yaml\n" + "\n".join(
                f"{rng.choice(NAMES)}: {rng.choice(WORDS)}" for _ in range(8)) + "\n```")
        elif roll < 0.85:
            parts.append("```json\n" + json.dumps({name: rng.choice(WORDS) for name in
                                                   rng.sample(NAMES, 6)}, indent=2) + "\n```")
        else:
            parts.append("| field | value |\n|---|---|\n" + "\n".join(
                f"| {rng.choice(NAMES)} | {rng.choice(WORDS)} |" for _ in range(5)))
    if secret := _secret(rng):
        parts.append(secret)
    return {"text": "\n\n".join(parts), "stop_reason": "end_turn",
            "usage": {"input_tokens": rng.randint(100, 9000), "output_tokens": rng.randint(10, 900)}}


def log_lines(rng: random.Random) -> dict:
    lines = []
    for index in range(rng.randint(20, 80)):
        level = rng.choice(("INFO", "INFO", "INFO", "DEBUG", "WARN", "ERROR"))
        fields = " ".join(f"{name}={rng.choice((rng.randint(0, 99999), rng.choice(WORDS)))}"
                          for name in rng.sample(NAMES, 4))
        lines.append(f"2026-12-18T10:{index % 60:02d}:{rng.randint(0, 59):02d}.{rng.randint(0, 999):03d}Z "
                     f"{level} [{rng.choice(('http', 'worker', 'db'))}] {_sentence(rng, 6)} {fields} "
                     f"url=https://{rng.choice(HOSTS)}/api/{rng.choice(WORDS)}?id={rng.randint(1, 999)}")
    if secret := _secret(rng):
        lines.insert(rng.randrange(len(lines)), secret)
    return {"stream": "stdout", "text": "\n".join(lines)}


def shell_command(rng: random.Random) -> dict:
    commands = []
    for _ in range(rng.randint(1, 8)):
        roll = rng.random()
        if roll < 0.25:
            commands.append(f"curl -sS -H 'Accept: application/json' "
                            f"https://{rng.choice(HOSTS)}/v1/{rng.choice(WORDS)}?limit={rng.randint(1, 99)}")
        elif roll < 0.45:
            commands.append(f"export {rng.choice(NAMES).upper()}={rng.choice(WORDS)}")
        elif roll < 0.65:
            commands.append(f"git -C /srv/{rng.choice(WORDS)} log --oneline -n {rng.randint(1, 50)}")
        elif roll < 0.8:
            commands.append(f"docker run --rm -u 1000:1000 -e REGION={rng.choice(WORDS)} "
                            f"image:{rng.randint(1, 9)}.{rng.randint(0, 9)} {rng.choice(WORDS)}")
        else:
            commands.append(f"python -m tool --{rng.choice(NAMES)} {rng.randint(0, 99)} "
                            f"--{rng.choice(NAMES)}='{_sentence(rng, 3)}' | tee /tmp/out.log")
    if secret := _secret(rng):
        commands.append(secret)
    return {"command": " && \\\n  ".join(commands), "cwd": "/srv/app", "exit_code": rng.randint(0, 1)}


GENERATORS = {"message": message, "tool_arguments": tool_arguments,
              "model_response": model_response, "log_lines": log_lines,
              "shell_command": shell_command}


def batches(count: int, seed: int = 500) -> list[list[tuple[str, dict]]]:
    """`count` batches of about `BATCH_BYTES` of JSON each, as (kind, payload)
    pairs, the kinds in turn."""
    rng = random.Random(seed)
    result = []
    for _ in range(count):
        batch: list[tuple[str, dict]] = []
        size = 0
        while size < BATCH_BYTES:
            kind = KINDS[len(batch) % len(KINDS)]
            payload = GENERATORS[kind](rng)
            batch.append((kind, payload))
            size += len(json.dumps(payload))
        result.append(batch)
    return result


def time_batch(batch: list[tuple[str, dict]]) -> tuple[float, dict[str, float]]:
    """The batch's redaction time in seconds, and the part of it each kind took."""
    by_kind = dict.fromkeys(KINDS, 0.0)
    clock = time.perf_counter
    batch_start = clock()
    for kind, payload in batch:
        start = clock()
        enforce("benchmark", payload)
        by_kind[kind] += clock() - start
    return clock() - batch_start, by_kind


def measure(batch_count: int, repeats: int) -> dict:
    prepared = batches(batch_count)
    time_batch(prepared[0])  # Warm the pattern caches.
    totals: list[float] = []
    kinds: dict[str, list[float]] = {kind: [] for kind in KINDS}
    for _ in range(repeats):
        for batch in prepared:
            total, by_kind = time_batch(batch)
            totals.append(total * 1000)
            for kind, seconds in by_kind.items():
                kinds[kind].append(seconds * 1000)
    sizes = [sum(len(json.dumps(payload)) for _, payload in batch) for batch in prepared]
    return {"batch_ms": summary(totals), "batch_bytes_mean": round(statistics.mean(sizes)),
            "events_per_batch": round(statistics.mean(len(batch) for batch in prepared)),
            "kind_ms_p50": {kind: round(statistics.median(samples), 3)
                            for kind, samples in kinds.items()}}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--batches", type=int, default=20)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--output", type=Path)
    arguments = parser.parse_args()
    report = {"host": host(), "result": measure(arguments.batches, arguments.repeats)}
    result = report["result"]
    print(f"{result['events_per_batch']} events, {result['batch_bytes_mean']} bytes per batch")
    print(f"batch p50 {result['batch_ms']['p50']:.1f} ms, p95 {result['batch_ms']['p95']:.1f} ms")
    for kind, value in result["kind_ms_p50"].items():
        print(f"  {kind:15} {value:9.1f} ms per batch (p50)")
    if arguments.output:
        arguments.output.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
