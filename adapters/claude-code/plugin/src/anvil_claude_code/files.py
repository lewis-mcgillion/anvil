"""File snapshots and working-tree manifests: the restore data of a session.

A snapshot is taken before and after every built-in tool call that edits a
file, so a replay can put the file back as it was before the call and apply
the recorded result instead of running the tool. A manifest of the working
tree (paths, sizes and SHA-256 digests, never contents) is taken at session
start and end, so changes no edit tool explains, such as a Bash command
writing a file, are still visible.

Everything here is bounded and reads without following symbolic links.
"""

from __future__ import annotations

import hashlib
import os
import stat
import time
from pathlib import Path
from typing import Any

#: Largest file whose text is recorded inline. Larger files keep their digest.
MAX_INLINE_BYTES = 64 * 1024
MAX_TREE_FILES = 5000
MAX_TREE_BYTES = 256 * 1024 * 1024
MAX_TREE_SECONDS = 2.0
SKIP_DIRS = frozenset({".git"})


def relative(path: str | os.PathLike[str], root: str | os.PathLike[str]) -> tuple[str, bool]:
    """``path`` relative to ``root`` in POSIX form, and whether it lies inside it."""
    absolute = Path(os.path.normpath(os.path.join(root, path)))
    base = Path(os.path.normpath(root))
    try:
        return absolute.relative_to(base).as_posix(), True
    except ValueError:
        return absolute.as_posix(), False


def _digest(path: Path) -> tuple[str, bytes | None]:
    """SHA-256 of a regular file, and its bytes when they fit inline."""
    hasher = hashlib.sha256()
    head = bytearray()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    with os.fdopen(descriptor, "rb") as handle:
        while chunk := handle.read(1024 * 1024):
            hasher.update(chunk)
            if len(head) <= MAX_INLINE_BYTES:
                head.extend(chunk[: MAX_INLINE_BYTES + 1 - len(head)])
    return hasher.hexdigest(), bytes(head) if len(head) <= MAX_INLINE_BYTES else None


def snapshot(path: str, root: str) -> dict[str, Any]:
    """The state of one file: absent, a symlink, or its digest and text."""
    name, inside = relative(path, root)
    record: dict[str, Any] = {"path": name}
    if not inside:
        record["outside_workspace"] = True
    target = Path(os.path.normpath(os.path.join(root, path)))
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        return record | {"exists": False}
    record["exists"] = True
    if stat.S_ISLNK(info.st_mode):
        return record | {"kind": "symlink", "target": os.readlink(target)}
    if not stat.S_ISREG(info.st_mode):
        return record | {"kind": "other"}
    digest, data = _digest(target)
    record |= {"kind": "file", "size": info.st_size, "sha256": digest,
               "mode": stat.S_IMODE(info.st_mode)}
    if data is None:
        return record | {"omitted": "size"}
    try:
        return record | {"content": data.decode("utf-8")}
    except UnicodeDecodeError:
        return record | {"omitted": "binary"}


def manifest(root: str) -> dict[str, Any]:
    """Digests of the regular files under ``root``, bounded in count, bytes and time.

    ``complete`` is false when a bound stopped the walk or a file could not be
    read, so a reader never mistakes a partial manifest for the whole tree.
    Entries are a list sorted by path, not an object keyed by path, so a file
    named like a credential (``secrets.env``) is not scrubbed as a key.
    """
    files: dict[str, dict[str, Any]] = {}
    complete = True
    total = 0
    deadline = time.monotonic() + MAX_TREE_SECONDS
    for directory, subdirectories, names in os.walk(root, followlinks=False):
        subdirectories[:] = sorted(d for d in subdirectories if d not in SKIP_DIRS)
        for name in sorted(names):
            path = Path(directory, name)
            if len(files) >= MAX_TREE_FILES or time.monotonic() > deadline:
                return _listed(files, False)
            try:
                info = os.lstat(path)
                if not stat.S_ISREG(info.st_mode):
                    continue
                if total + info.st_size > MAX_TREE_BYTES:
                    complete = False
                    continue
                total += info.st_size
                digest, _ = _digest(path)
            except OSError:
                complete = False
                continue
            files[relative(path, root)[0]] = {"sha256": digest, "size": info.st_size}
    return _listed(files, complete)


def _listed(files: dict[str, dict[str, Any]], complete: bool) -> dict[str, Any]:
    return {"files": [{"path": path} | files[path] for path in sorted(files)], "complete": complete}


def by_path(tree: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["path"]: {k: v for k, v in entry.items() if k != "path"}
            for entry in tree.get("files", [])}
