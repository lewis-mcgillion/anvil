"""Every adapter's ``anvil-schema`` requirement admits the SDK in this repository.

An adapter that pins an older ``anvil-schema`` cannot be installed beside the
current SDK or beside another adapter that needs it (issue #480).
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[1]
SDK_NAME = canonicalize_name("anvil-schema")
ADAPTER_PROJECTS = sorted((ROOT / "adapters").glob("*/pyproject.toml"))


def _sdk_version() -> Version:
    project = tomllib.loads((ROOT / "sdk/python/pyproject.toml").read_text())["project"]
    assert canonicalize_name(project["name"]) == SDK_NAME
    return Version(project["version"])


def _sdk_requirements(pyproject: Path) -> list[Requirement]:
    project = tomllib.loads(pyproject.read_text())["project"]
    declared = list(project.get("dependencies", []))
    for extra in project.get("optional-dependencies", {}).values():
        declared.extend(extra)
    return [req for req in map(Requirement, declared) if canonicalize_name(req.name) == SDK_NAME]


def test_adapters_are_discovered() -> None:
    names = {path.parent.name for path in ADAPTER_PROJECTS}
    assert {"claude-agent-sdk", "claude-code", "google-adk"} <= names


@pytest.mark.parametrize("pyproject", ADAPTER_PROJECTS, ids=lambda path: path.parent.name)
def test_adapter_sdk_requirement_admits_repository_sdk(pyproject: Path) -> None:
    sdk_version = _sdk_version()
    requirements = _sdk_requirements(pyproject)
    assert requirements, f"{pyproject.relative_to(ROOT)} declares no anvil-schema requirement"
    for req in requirements:
        assert req.specifier.contains(sdk_version, prereleases=True), (
            f"{pyproject.relative_to(ROOT)} requires {req}, which excludes "
            f"anvil-schema {sdk_version} from sdk/python/pyproject.toml"
        )


def test_server_declares_the_repository_sdk() -> None:
    """``anvil_server`` imports ``anvil_schema`` at runtime, so it is a runtime dependency (issue #543)."""
    pyproject = ROOT / "server/pyproject.toml"
    project = tomllib.loads(pyproject.read_text())["project"]
    requirements = [req for req in map(Requirement, project["dependencies"])
                    if canonicalize_name(req.name) == SDK_NAME]
    assert requirements, "server/pyproject.toml does not declare anvil-schema in dependencies"
    for req in requirements:
        assert req.specifier.contains(_sdk_version(), prereleases=True), req
