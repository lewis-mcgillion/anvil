"""Mutation-test the functions a change touched. Run through scripts/mutation.sh.

Usage: mutation.py MERGE_BASE FILE...

Each FILE is a changed source file under one of PACKAGES. The score covers the
top-level functions and methods the diff touched and nothing else, so a small
untested function cannot hide behind well-tested code in the same file.
"""

import ast
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = (Path("server"), Path("sdk/python"))
KILLED = {"killed", "timeout"}
SHOWN_PER_FUNCTION = 3


def changed_lines(merge_base: str, path: str) -> set[int]:
    diff = git("diff", "-U0", merge_base, "--", path)
    lines: set[int] = set()
    for start, count in re.findall(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", diff, re.M):
        start, count = int(start), int(count or 1)
        # A pure deletion (count 0) sits between line `start` and the next one.
        lines.update(range(start, start + count) if count else (start, start + 1))
    return lines


def touched_functions(source: str, lines: set[int]) -> list[str]:
    """mutmut's mangled names for the top-level functions and methods that overlap `lines`."""
    defs = []
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defs.append((f"x_{node.name}", node))
        elif isinstance(node, ast.ClassDef):
            defs += [
                (f"xǁ{node.name}ǁ{f.name}", f)
                for f in node.body
                if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
            ]
    names = []
    for name, f in defs:
        first = min([f.lineno, *(d.lineno for d in f.decorator_list)])
        if lines & set(range(first, f.end_lineno + 1)):
            names.append(name)
    return names


def run_package(package: Path, files: list[Path], globs: list[str]) -> dict[str, str]:
    """Run mutmut in `package` and return the status of each mutant matching `globs`."""
    cwd = ROOT / package
    config = cwd / "setup.cfg"
    if git("ls-files", "--", str(config)).strip():
        sys.exit(f"mutation: {config} is tracked; this script writes its own mutmut config there")
    # mutmut works in <package>/mutants. Tests find repo files through
    # Path(__file__).parents[n], so that is a link to a directory beside the package.
    link, copy = cwd / "mutants", cwd.parent / f"{cwd.name}.mutants"
    clean(config, link, copy)
    sources = sorted({f.parts[0] for f in files})
    # forkserver runs the stats, clean and mutant runs each in a fresh fork, so
    # state one test run leaves in a module never reaches the next.
    config.write_text(mutmut_config(cwd, sources, files))
    copy.mkdir()
    link.symlink_to(copy, target_is_directory=True)
    try:
        with tempfile.TemporaryFile("w+") as log:
            started = time.monotonic()
            run = subprocess.run(
                [sys.executable, "-m", "mutmut", "run", *globs],
                cwd=cwd, env=mutmut_env(package), stdout=log, stderr=subprocess.STDOUT,
            )
            print(f"mutation: mutmut ran in {package} for {time.monotonic() - started:.0f}s")
            log.seek(0)
            output = log.read()
        listing = subprocess.run(
            [sys.executable, "-m", "mutmut", "results", "--all", "true"],
            cwd=cwd, env=mutmut_env(package), capture_output=True, text=True, check=True,
        ).stdout
        statuses = {
            name: status
            for name, _, status in (line.strip().rpartition(": ") for line in listing.splitlines() if ": " in line)
            if any(fnmatch.fnmatchcase(name, g) for g in globs)
        }
        # mutmut refuses a filter that matches nothing: the touched functions have no mutants.
        if run.returncode and not (not statuses and "nothing matches" in output):
            print(output[-6000:])
            sys.exit(f"mutation: mutmut failed in {package} with exit code {run.returncode}")
        survivors = defaultdict(list)
        for name, status in sorted(statuses.items()):
            if status not in KILLED | {"skipped"}:
                survivors[function_of(name)].append(name)
        for name in (n for names in survivors.values() for n in names[:SHOWN_PER_FUNCTION]):
            shown = subprocess.run([sys.executable, "-m", "mutmut", "show", name], cwd=cwd, capture_output=True, text=True)
            print("\n" + shown.stdout.strip())
        return statuses
    finally:
        clean(config, link, copy)


def mutmut_config(cwd: Path, sources: list[str], files: list[Path]) -> str:
    """The mutmut config for `cwd`, which mutates `files` within the packages `sources`."""
    # mutmut's copy holds only the mutated packages and removes `cwd` from
    # sys.path, so an unmutated sibling (anvil beside anvil_schema) would be
    # imported through the venv's editable install, from whichever checkout
    # that points at. Copy the siblings so the tests run this branch's code.
    siblings = sorted(
        path.name for path in cwd.iterdir() if (path / "__init__.py").is_file() and path.name not in sources
    )
    return (
        "[mutmut]\nprocess_isolation = forkserver\n"
        + "source_paths =\n" + "".join(f"    {s}\n" for s in sources)
        + "only_mutate =\n" + "".join(f"    {f.as_posix()}\n" for f in files)
        + ("also_copy =\n" + "".join(f"    {s}\n" for s in siblings) if siblings else "")
    )


def mutmut_env(package: Path) -> dict[str, str]:
    """The environment for mutmut in `package`: the other packages import from this checkout."""
    others = [str(ROOT / p) for p in PACKAGES if p != package]
    inherited = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    return {**os.environ, "PYTHONPATH": os.pathsep.join(others + inherited)}


def clean(config: Path, link: Path, copy: Path) -> None:
    config.unlink(missing_ok=True)
    link.unlink(missing_ok=True)
    shutil.rmtree(copy, ignore_errors=True)


def function_of(mutant: str) -> str:
    return mutant.partition("__mutmut_")[0]


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True).stdout


def summary(counts: Counter[str]) -> str:
    killed = sum(n for s, n in counts.items() if s in KILLED)
    rest = "".join(f", {n} {s}" for s, n in sorted(counts.items()) if s not in KILLED)
    return f"{killed} of {sum(counts.values())} killed{rest}"


def main(merge_base: str, paths: list[str]) -> int:
    threshold = json.loads((ROOT / "factory.config.json").read_text())["mutationThreshold"]
    targets: dict[Path, tuple[list[Path], list[str]]] = defaultdict(lambda: ([], []))
    for path in paths:
        package = next(p for p in PACKAGES if Path(path).is_relative_to(p))
        relative = Path(path).relative_to(package)
        module = ".".join(relative.with_suffix("").parts).removesuffix(".__init__")
        names = touched_functions((ROOT / path).read_text(), changed_lines(merge_base, path))
        print(f"mutation: {path}: {', '.join(names) or 'no functions touched'}")
        if names:
            files, globs = targets[package]
            files.append(relative)
            globs += [f"{module}.{name}__mutmut_*" for name in names]

    statuses: dict[str, str] = {}
    for package, (files, globs) in targets.items():
        statuses |= run_package(package, files, globs)

    by_function: dict[str, Counter[str]] = defaultdict(Counter)
    for name, status in statuses.items():
        by_function[function_of(name)][status] += 1
    print()
    for function, counts in sorted(by_function.items()):
        print(f"mutation: {function}: {summary(counts)}")

    tested = [s for s in statuses.values() if s != "skipped"]
    if not tested:
        print("mutation: the changed functions produced no mutants, nothing to score")
        return 0
    killed = sum(s in KILLED for s in tested)
    score = 100 * killed / len(tested)
    print(f"mutation: score {score:.1f}% ({summary(Counter(tested))}), threshold {threshold}%")
    if score < threshold:
        print("mutation: below threshold. Add assertions that fail for the surviving mutants above.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
