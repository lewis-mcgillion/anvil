from dataclasses import replace
import asyncio
from types import SimpleNamespace
import socket

import pytest

from anvil_server.runner_policy import IsolationUnavailable, RunnerLaunch, container_arguments, supervise_container, verify_runner_image_config, verify_local_runner_image, prepare_runner_socket_directory


def safe_launch():
    return RunnerLaunch("anvil/runner@sha256:" + "a" * 64, True, True, True, True, True, True,
                        image_environment_verified=True)


def test_isolated_launch_policy_accepts_enforced_controls():
    safe_launch().validate()


def test_socket_directory_provisioning_fails_without_owner_privileges(tmp_path, monkeypatch):
    def denied(*args):
        raise PermissionError("operation not permitted")

    monkeypatch.setattr("anvil_server.runner_policy.os.chown", denied)
    directory = tmp_path / "sandbox-uds"
    with pytest.raises(IsolationUnavailable, match="Cannot provision"):
        prepare_runner_socket_directory(directory)
    assert not directory.exists()


def test_production_sandbox_identity_is_nobody(tmp_path, monkeypatch):
    import anvil_server.runner_policy as runner_policy

    assert (runner_policy.SANDBOX_UID, runner_policy.SANDBOX_GID) == (65534, 65534)
    owners = []
    monkeypatch.setattr("anvil_server.runner_policy.os.chown", lambda path, uid, gid: owners.append((uid, gid)))
    try:
        prepare_runner_socket_directory(tmp_path / "sandbox-uds")
    except IsolationUnavailable:
        pass  # the stubbed chown leaves the directory host-owned unless the host is nobody
    assert owners == [(65534, 65534)]


def test_runner_image_identity_check_uses_the_sandbox_identity(monkeypatch):
    monkeypatch.setattr("anvil_server.runner_policy.SANDBOX_UID", 4242)
    monkeypatch.setattr("anvil_server.runner_policy.SANDBOX_GID", 4243)
    assert verify_runner_image_config({"config": {"Env": [], "User": "4242:4243"}})
    with pytest.raises(IsolationUnavailable):
        verify_runner_image_config({"config": {"Env": [], "User": "65534:65534"}})


def test_socket_directory_provisioning_requires_new_path(tmp_path):
    with pytest.raises(IsolationUnavailable, match="new and absolute"):
        prepare_runner_socket_directory(tmp_path)


def test_runner_image_rejects_credentials_ports_and_volumes():
    assert verify_runner_image_config({"config": {"Env": ["PATH=/usr/bin", "HOME=/tmp"], "User": "65534:65534"}})
    for config in ({"config": {"Env": ["API_KEY=secret"]}},
                   {"config": {"Env": [], "ExposedPorts": {"443/tcp": {}}}},
                   {"config": {"Env": [], "Volumes": {"/host": {}}}},
                   {"config": {"Env": [], "User": "root"}},
                   {"config": {"Env": [], "User": "root:65534"}},
                   {"config": {"Env": [], "User": "1000:1000"}},
                   {"config": {"Env": [], "User": "65534"}}):
        with pytest.raises(IsolationUnavailable):
            verify_runner_image_config(config)


@pytest.mark.asyncio
async def test_local_image_verification_rejects_digest_mismatch(monkeypatch):
    class Inspected:
        returncode = 0

        async def communicate(self):
            return (b'[{"RepoDigests":["anvil/runner@sha256:' + b'b' * 64
                    + b'"],"Config":{"Env":[],"User":"65534:65534"}}]', b'')

    async def spawn(*args, **kwargs):
        return Inspected()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(IsolationUnavailable, match="digest"):
        await verify_local_runner_image(safe_launch())


@pytest.mark.asyncio
async def test_local_image_verification_fails_without_runtime(monkeypatch):
    async def spawn(*args, **kwargs):
        raise FileNotFoundError("docker")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(IsolationUnavailable, match="unavailable"):
        await verify_local_runner_image(safe_launch())


@pytest.mark.parametrize("control", ["network_disabled", "read_only_root", "no_new_privileges",
                                           "drop_all_capabilities", "seccomp_enforced", "uds_only"])
def test_missing_isolation_control_fails_closed(control):
    with pytest.raises(IsolationUnavailable):
        replace(safe_launch(), **{control: False}).validate()


def test_mutable_image_mounts_and_credentials_are_rejected():
    for variant in (replace(safe_launch(), image="anvil/runner:latest"),
                    replace(safe_launch(), host_mounts=("/var/run/docker.sock",)),
                    replace(safe_launch(), inherited_secrets=("PRODUCTION_API_KEY",)),
                    replace(safe_launch(), image_environment_verified=False)):
        with pytest.raises(IsolationUnavailable):
            variant.validate()


def test_container_arguments_enforce_isolation(tmp_path):
    directory = tmp_path / "uds"
    directory.mkdir(mode=0o700)
    profile = tmp_path / "seccomp.json"
    profile.write_text('{"defaultAction":"SCMP_ACT_ERRNO"}')
    profile.chmod(0o600)
    with socket.socket(socket.AF_UNIX) as supervisor:
        supervisor.bind(str(directory / "supervisor.sock"))
        with pytest.MonkeyPatch.context() as monkeypatch:
            original_stat = type(directory).stat

            def stat_as_sandbox_identity(path, *args, **kwargs):
                result = original_stat(path, *args, **kwargs)
                if path == directory or path == directory / "supervisor.sock":
                    return SimpleNamespace(st_mode=result.st_mode, st_uid=65534)
                return result

            monkeypatch.setattr(type(directory), "stat", stat_as_sandbox_identity)
            arguments = container_arguments(safe_launch(), directory, profile)
        assert "--network=none" in arguments
        assert "--pull=never" in arguments
        assert "--cap-drop=ALL" in arguments
        assert "--read-only" in arguments
        assert "--user=65534:65534" in arguments
        assert "--ipc=private" in arguments
        assert "--cgroupns=private" in arguments
        assert not any(argument.startswith(("--pid=", "--uts=", "--userns=")) for argument in arguments)
        assert "--ulimit=core=0:0" in arguments
        assert "--network=none" in arguments
        assert arguments[-1] == safe_launch().image


def test_container_arguments_reject_missing_socket_and_unsafe_paths(tmp_path):
    directory = tmp_path / "uds"
    directory.mkdir(mode=0o700)
    profile = tmp_path / "seccomp.json"
    profile.write_text('{"defaultAction":"SCMP_ACT_ERRNO"}')
    profile.chmod(0o600)
    with pytest.raises(IsolationUnavailable, match="socket"):
        container_arguments(safe_launch(), directory, profile)
    with socket.socket(socket.AF_UNIX) as supervisor:
        supervisor.bind(str(directory / "supervisor.sock"))
        directory.chmod(0o777)
        with pytest.raises(IsolationUnavailable, match="writable"):
            container_arguments(safe_launch(), directory, profile)


def test_container_arguments_reject_host_owned_socket(tmp_path):
    directory = tmp_path / "uds"
    directory.mkdir(mode=0o700)
    profile = tmp_path / "seccomp.json"
    profile.write_text('{"defaultAction":"SCMP_ACT_ERRNO"}')
    profile.chmod(0o600)
    with socket.socket(socket.AF_UNIX) as supervisor:
        supervisor.bind(str(directory / "supervisor.sock"))
        if directory.stat().st_uid != 65534:
            with pytest.raises(IsolationUnavailable, match="sandbox identity"):
                container_arguments(safe_launch(), directory, profile)


def test_seccomp_profile_must_deny_by_default(tmp_path):
    directory = tmp_path / "uds"
    directory.mkdir(mode=0o700)
    profile = tmp_path / "seccomp.json"
    profile.write_text('{"defaultAction":"SCMP_ACT_ALLOW"}')
    profile.chmod(0o600)
    with pytest.raises(IsolationUnavailable, match="deny syscalls"):
        container_arguments(safe_launch(), directory, profile)


def test_seccomp_profile_rejects_privileged_syscall_allow_rules(tmp_path):
    directory = tmp_path / "uds"
    directory.mkdir(mode=0o700)
    profile = tmp_path / "seccomp.json"
    profile.write_text('{"defaultAction":"SCMP_ACT_ERRNO","syscalls":['
                       '{"names":["mount"],"action":"SCMP_ACT_ALLOW"}]}')
    profile.chmod(0o600)
    with pytest.raises(IsolationUnavailable, match="privileged"):
        container_arguments(safe_launch(), directory, profile)


@pytest.mark.parametrize("action,names", [(None, ["read"]), ("SCMP_ACT_UNKNOWN", ["read"]),
                                           ("SCMP_ACT_ALLOW", []), ("SCMP_ACT_ALLOW", [""])])
def test_seccomp_profile_rejects_malformed_rules(tmp_path, action, names):
    import json

    directory = tmp_path / "uds"
    directory.mkdir(mode=0o700)
    profile = tmp_path / "seccomp.json"
    profile.write_text(json.dumps({"defaultAction": "SCMP_ACT_ERRNO", "syscalls": [
        {"names": names, "action": action}]}))
    profile.chmod(0o600)
    with pytest.raises(IsolationUnavailable, match="privileged syscalls"):
        container_arguments(safe_launch(), directory, profile)


@pytest.mark.parametrize("names", [None, "mount", [3]])
def test_seccomp_profile_rejects_malformed_syscall_names(tmp_path, names):
    import json

    directory = tmp_path / "uds"
    directory.mkdir(mode=0o700)
    profile = tmp_path / "seccomp.json"
    profile.write_text(json.dumps({"defaultAction": "SCMP_ACT_ERRNO", "syscalls": [
        {"names": names, "action": "SCMP_ACT_ALLOW"},
    ]}))
    profile.chmod(0o600)
    with pytest.raises(IsolationUnavailable, match="privileged"):
        container_arguments(safe_launch(), directory, profile)


@pytest.mark.asyncio
async def test_supervisor_rejects_invalid_budget_before_launch(tmp_path):
    with pytest.raises(IsolationUnavailable, match="timeout"):
        await supervise_container(safe_launch(), tmp_path, tmp_path, timeout_seconds=0)


@pytest.mark.asyncio
async def test_supervisor_fails_closed_without_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr("anvil_server.runner_policy.container_arguments", lambda *args: ("docker", "run", "image"))
    directory = tmp_path / "uds"
    directory.mkdir(mode=0o700)
    profile = tmp_path / "seccomp.json"
    profile.write_text('{"defaultAction":"SCMP_ACT_ERRNO"}')
    profile.chmod(0o600)
    async def missing_runtime(*args, **kwargs):
        raise FileNotFoundError("docker")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", missing_runtime)
    with socket.socket(socket.AF_UNIX) as supervisor:
        supervisor.bind(str(directory / "supervisor.sock"))
        with pytest.raises(IsolationUnavailable, match="runtime"):
            await supervise_container(safe_launch(), directory, profile)


@pytest.mark.asyncio
async def test_supervisor_kills_timed_out_runner(tmp_path, monkeypatch):
    monkeypatch.setattr("anvil_server.runner_policy.container_arguments", lambda *args: ("docker", "run", "image"))
    directory = tmp_path / "uds"
    directory.mkdir(mode=0o700)
    profile = tmp_path / "seccomp.json"
    profile.write_text('{"defaultAction":"SCMP_ACT_ERRNO"}')
    profile.chmod(0o600)
    killed = []

    class HungProcess:
        pid = 4242
        returncode = None

        async def wait(self):
            if not killed:
                await asyncio.sleep(10)
            self.returncode = -9
            return self.returncode

    async def fake_spawn(*args, **kwargs):
        return HungProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)
    monkeypatch.setattr("anvil_server.runner_policy.os.killpg", lambda pid, signal: killed.append(pid))
    with socket.socket(socket.AF_UNIX) as supervisor:
        supervisor.bind(str(directory / "supervisor.sock"))
        with pytest.raises(IsolationUnavailable, match="timed out"):
            await supervise_container(safe_launch(), directory, profile, timeout_seconds=0.001)
    assert killed == [4242]


@pytest.mark.asyncio
async def test_supervisor_rejects_nonzero_container_exit(tmp_path, monkeypatch):
    monkeypatch.setattr("anvil_server.runner_policy.container_arguments", lambda *args: ("docker", "run", "image"))

    class FailedProcess:
        returncode = 125

        async def wait(self):
            return self.returncode

    async def fake_spawn(*args, **kwargs):
        return FailedProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)
    with pytest.raises(IsolationUnavailable, match="125"):
        await supervise_container(safe_launch(), tmp_path, tmp_path)


@pytest.mark.asyncio
async def test_supervisor_cancellation_waits_for_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr("anvil_server.runner_policy.container_arguments", lambda *args: ("docker", "run", "image"))
    started = asyncio.Event()
    killed = asyncio.Event()

    class RunningProcess:
        pid = 4242
        returncode = None

        async def wait(self):
            started.set()
            await killed.wait()
            self.returncode = -9
            return -9

    async def fake_spawn(*args, **kwargs):
        return RunningProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)
    monkeypatch.setattr("anvil_server.runner_policy.os.killpg", lambda *args: killed.set())
    task = asyncio.create_task(supervise_container(safe_launch(), tmp_path, tmp_path))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert killed.is_set()


@pytest.mark.asyncio
async def test_supervisor_reports_cleanup_deadline(tmp_path, monkeypatch):
    monkeypatch.setattr("anvil_server.runner_policy.container_arguments", lambda *args: ("docker", "run", "image"))

    class DoneProcess:
        returncode = 0

        async def wait(self):
            return 0

    async def fake_spawn(*args, **kwargs):
        return DoneProcess()

    async def stalled_cleanup(*args, **kwargs):
        raise asyncio.TimeoutError

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)
    monkeypatch.setattr("anvil_server.runner_policy._reclaim_container", stalled_cleanup)
    with pytest.raises(IsolationUnavailable, match="cleanup exceeded"):
        await supervise_container(safe_launch(), tmp_path, tmp_path)


@pytest.mark.parametrize("listings,reclaimed", [
    ([b"c" * 64 + b"\n", b""], True),
    ([None], False),
])
@pytest.mark.asyncio
async def test_cleanup_waits_for_a_container_docker_is_already_removing(tmp_path, monkeypatch,
                                                                       listings, reclaimed):
    from anvil_server.runner_policy import _reclaim_container
    container_id_file = tmp_path / "container-id"
    container_id_file.write_text("c" * 64)
    calls = []

    class Docker:
        def __init__(self, arguments):
            calls.append(arguments[1])
            if arguments[1] == "rm":
                # `docker run --rm` is removing the exited container.
                self.returncode, self.output = 1, b""
            else:
                listed = listings.pop(0)
                self.returncode, self.output = (1, b"") if listed is None else (0, listed)

        async def wait(self):
            return 0

        async def communicate(self):
            return self.output, None

    async def fake_spawn(*arguments, **kwargs):
        return Docker(arguments)

    class Exited:
        returncode = 0

        async def wait(self):
            return 0

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)
    if reclaimed:
        await _reclaim_container(Exited(), container_id_file)
        assert calls == ["rm", "ps", "rm", "ps"]
    else:
        with pytest.raises(IsolationUnavailable, match="cleanup failed"):
            await _reclaim_container(Exited(), container_id_file)


# The tests below run the real ownership checks: they set the sandbox identity
# to the identity the tests run as, so a socket directory and socket created
# here are genuinely sandbox-owned without root.

@pytest.fixture
def sandbox_is_me(monkeypatch):
    import os

    monkeypatch.setattr("anvil_server.runner_policy.SANDBOX_UID", os.geteuid())
    monkeypatch.setattr("anvil_server.runner_policy.SANDBOX_GID", os.getegid())
    return os.geteuid(), os.getegid()


@pytest.fixture
def runner_paths(tmp_path, sandbox_is_me):
    """A valid socket directory with a bound supervisor socket and a valid seccomp profile."""
    import json
    import tempfile
    from pathlib import Path

    # A Unix socket path is limited to 107 bytes, which tmp_path can exceed.
    sockets = tempfile.TemporaryDirectory(prefix="anvil-policy-", dir="/tmp")
    directory = Path(sockets.name) / "uds"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    profile = tmp_path / "seccomp.json"
    profile.write_text(json.dumps({"defaultAction": "SCMP_ACT_ERRNO", "syscalls": []}))
    profile.chmod(0o600)
    supervisor = socket.socket(socket.AF_UNIX)
    supervisor.bind(str(directory / "supervisor.sock"))
    (directory / "supervisor.sock").chmod(0o600)
    try:
        yield directory, profile
    finally:
        supervisor.close()
        sockets.cleanup()


def write_profile(profile, document):
    import json

    profile.write_text(json.dumps(document))


def test_container_arguments_are_exactly_the_isolated_docker_invocation(runner_paths, sandbox_is_me):
    directory, profile = runner_paths
    uid, gid = sandbox_is_me
    assert container_arguments(safe_launch(), directory, profile) == (
        "docker", "run", "--rm", "--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
        "--ipc=private", "--cgroupns=private",
        "--env=PATH=/usr/bin:/bin",
        "--security-opt=no-new-privileges", f"--security-opt=seccomp={profile}",
        "--pids-limit=64", "--memory=512m", "--cpus=1", f"--user={uid}:{gid}",
        "--ulimit=nofile=64:64", "--ulimit=core=0:0",
        "--env=HOME=/tmp", "--tmpfs=/tmp:rw,noexec,nosuid,size=16m",
        f"--mount=type=bind,src={directory},dst=/run/anvil,readonly",
        safe_launch().image,
    )


def test_container_arguments_validate_the_launch_first(runner_paths):
    directory, profile = runner_paths
    with pytest.raises(IsolationUnavailable, match="immutable image digest"):
        container_arguments(replace(safe_launch(), image="anvil/runner:latest"), directory, profile)


@pytest.mark.parametrize("default_action", ["SCMP_ACT_ERRNO", "SCMP_ACT_KILL", "SCMP_ACT_KILL_PROCESS",
                                            "SCMP_ACT_KILL_THREAD"])
def test_seccomp_profile_accepts_every_deny_by_default_action(runner_paths, default_action):
    directory, profile = runner_paths
    write_profile(profile, {"defaultAction": default_action})
    assert container_arguments(safe_launch(), directory, profile)[-1] == safe_launch().image


@pytest.mark.parametrize("document", [["SCMP_ACT_ERRNO"], {}, {"defaultAction": "SCMP_ACT_LOG"},
                                      {"defaultAction": "SCMP_ACT_TRAP"}])
def test_seccomp_profile_without_a_deny_default_is_rejected(runner_paths, document):
    directory, profile = runner_paths
    write_profile(profile, document)
    with pytest.raises(IsolationUnavailable, match="deny syscalls by default"):
        container_arguments(safe_launch(), directory, profile)


@pytest.mark.parametrize("action", ["SCMP_ACT_ALLOW", "SCMP_ACT_ERRNO", "SCMP_ACT_KILL",
                                    "SCMP_ACT_KILL_PROCESS", "SCMP_ACT_KILL_THREAD", "SCMP_ACT_TRAP",
                                    "SCMP_ACT_LOG", "SCMP_ACT_NOTIFY", "SCMP_ACT_TRACE"])
def test_seccomp_profile_accepts_every_known_rule_action(runner_paths, action):
    directory, profile = runner_paths
    write_profile(profile, {"defaultAction": "SCMP_ACT_ERRNO",
                            "syscalls": [{"names": ["read", "write"], "action": action}]})
    assert container_arguments(safe_launch(), directory, profile)[-1] == safe_launch().image


@pytest.mark.parametrize("name", ["mount", "umount2", "ptrace", "bpf", "setns", "unshare", "keyctl"])
def test_seccomp_profile_may_deny_but_never_allow_privileged_syscalls(runner_paths, name):
    directory, profile = runner_paths
    write_profile(profile, {"defaultAction": "SCMP_ACT_ERRNO",
                            "syscalls": [{"names": [name], "action": "SCMP_ACT_ERRNO"}]})
    assert container_arguments(safe_launch(), directory, profile)[-1] == safe_launch().image
    # Hidden behind an allowed benign syscall in the same rule, or in a later rule.
    for rules in ([{"names": ["read", name], "action": "SCMP_ACT_ALLOW"}],
                  [{"names": ["read"], "action": "SCMP_ACT_ALLOW"},
                   {"names": [name], "action": "SCMP_ACT_ALLOW"}]):
        write_profile(profile, {"defaultAction": "SCMP_ACT_ERRNO", "syscalls": rules})
        with pytest.raises(IsolationUnavailable, match="forbidden privileged syscalls"):
            container_arguments(safe_launch(), directory, profile)


@pytest.mark.parametrize("syscalls", [{"names": ["read"]}, "read", [["read"]],
                                      [{"names": ["read"], "action": "SCMP_ACT_ALLOW"}, None]])
def test_seccomp_profile_rejects_malformed_rule_lists(runner_paths, syscalls):
    directory, profile = runner_paths
    write_profile(profile, {"defaultAction": "SCMP_ACT_ERRNO", "syscalls": syscalls})
    with pytest.raises(IsolationUnavailable, match="forbidden privileged syscalls"):
        container_arguments(safe_launch(), directory, profile)


@pytest.mark.parametrize("content", ["{not json", b"\xff\xfe"])
def test_seccomp_profile_must_be_readable_json(runner_paths, content):
    directory, profile = runner_paths
    if isinstance(content, bytes):
        profile.write_bytes(content)
    else:
        profile.write_text(content)
    with pytest.raises(IsolationUnavailable, match="unreadable or invalid"):
        container_arguments(safe_launch(), directory, profile)


def test_container_arguments_require_absolute_non_symlinked_paths(runner_paths, tmp_path, monkeypatch):
    from pathlib import Path

    directory, profile = runner_paths
    linked_directory = tmp_path / "linked-uds"
    linked_directory.symlink_to(directory)
    linked_profile = tmp_path / "linked-seccomp.json"
    linked_profile.symlink_to(profile)
    monkeypatch.chdir(tmp_path)
    for socket_directory, seccomp_profile in ((linked_directory, profile), (directory, linked_profile),
                                              (Path("linked-uds"), profile),
                                              (directory, Path("seccomp.json"))):
        with pytest.raises(IsolationUnavailable, match="absolute and non-symlinked"):
            container_arguments(safe_launch(), socket_directory, seccomp_profile)


def test_container_arguments_require_existing_directory_and_profile(runner_paths, tmp_path):
    directory, profile = runner_paths
    for socket_directory, seccomp_profile in ((tmp_path / "absent", profile), (profile, profile),
                                              (directory, tmp_path / "absent.json"),
                                              (directory, directory)):
        with pytest.raises(IsolationUnavailable, match="must exist"):
            container_arguments(safe_launch(), socket_directory, seccomp_profile)


@pytest.mark.parametrize("target,mode", [("directory", 0o720), ("directory", 0o702),
                                         ("profile", 0o620), ("profile", 0o602)])
def test_container_arguments_reject_group_or_world_writable_paths(runner_paths, target, mode):
    directory, profile = runner_paths
    (directory if target == "directory" else profile).chmod(mode)
    with pytest.raises(IsolationUnavailable, match="group/world writable"):
        container_arguments(safe_launch(), directory, profile)


def test_container_arguments_require_a_real_supervisor_socket(runner_paths, tmp_path):
    directory, profile = runner_paths
    socket_path = directory / "supervisor.sock"
    socket_path.unlink()
    for prepare in (lambda: None,
                    lambda: socket_path.write_text("not a socket"),
                    lambda: socket_path.symlink_to(profile)):
        socket_path.unlink(missing_ok=True)
        prepare()
        with pytest.raises(IsolationUnavailable, match="supervisor socket is missing"):
            container_arguments(safe_launch(), directory, profile)


def test_container_arguments_require_sandbox_owned_directory_and_socket(runner_paths, monkeypatch):
    import os

    directory, profile = runner_paths
    socket_path = directory / "supervisor.sock"
    original_stat = type(directory).stat

    def owned_by_other(*paths):
        def stat(path, *args, **kwargs):
            result = original_stat(path, *args, **kwargs)
            if path in paths:
                return SimpleNamespace(st_mode=result.st_mode, st_uid=os.geteuid() + 1)
            return result
        return stat

    for paths in ((directory,), (socket_path,)):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(type(directory), "stat", owned_by_other(*paths))
            with pytest.raises(IsolationUnavailable, match="owned by the sandbox identity"):
                container_arguments(safe_launch(), directory, profile)


def test_container_arguments_require_sandbox_access_to_the_socket(runner_paths):
    directory, profile = runner_paths
    socket_path = directory / "supervisor.sock"
    original_stat = type(directory).stat

    def unsearchable_directory(path, *args, **kwargs):
        # A directory the sandbox cannot search: reported, not applied, so a
        # non-root test run can still look inside it.
        result = original_stat(path, *args, **kwargs)
        if path == directory:
            return SimpleNamespace(st_mode=result.st_mode & ~0o100, st_uid=result.st_uid)
        return result

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(type(directory), "stat", unsearchable_directory)
        with pytest.raises(IsolationUnavailable, match="accessible to the sandbox identity"):
            container_arguments(safe_launch(), directory, profile)
    socket_path.chmod(0o400)
    with pytest.raises(IsolationUnavailable, match="accessible to the sandbox identity"):
        container_arguments(safe_launch(), directory, profile)
    socket_path.chmod(0o200)
    assert container_arguments(safe_launch(), directory, profile)[-1] == safe_launch().image


def test_socket_directory_is_created_private_and_sandbox_owned(tmp_path, sandbox_is_me):
    import os

    directory = tmp_path / "sandbox-uds"
    old_umask = os.umask(0)
    try:
        prepare_runner_socket_directory(directory)
    finally:
        os.umask(old_umask)
    status = directory.stat()
    assert directory.is_dir()
    assert (status.st_mode & 0o777, status.st_uid, status.st_gid) == (0o700, *sandbox_is_me)


def test_socket_directory_is_chowned_to_the_sandbox_identity(tmp_path, monkeypatch):
    owners = []
    monkeypatch.setattr("anvil_server.runner_policy.SANDBOX_UID", 4242)
    monkeypatch.setattr("anvil_server.runner_policy.SANDBOX_GID", 4243)
    monkeypatch.setattr("anvil_server.runner_policy.os.chown",
                        lambda path, uid, gid: owners.append((path, uid, gid)))
    directory = tmp_path / "sandbox-uds"
    with pytest.raises(IsolationUnavailable, match="ownership verification failed"):
        prepare_runner_socket_directory(directory)
    assert owners == [(directory, 4242, 4243)]


@pytest.mark.parametrize("owner", ["uid", "gid"])
def test_socket_directory_ownership_is_verified_for_user_and_group(tmp_path, monkeypatch, sandbox_is_me, owner):
    uid, gid = sandbox_is_me
    # chown reports success but the directory keeps the other identity.
    monkeypatch.setattr("anvil_server.runner_policy.os.chown", lambda *args: None)
    if owner == "uid":
        monkeypatch.setattr("anvil_server.runner_policy.SANDBOX_UID", uid + 1)
    else:
        monkeypatch.setattr("anvil_server.runner_policy.SANDBOX_GID", gid + 1)
    with pytest.raises(IsolationUnavailable, match="ownership verification failed"):
        prepare_runner_socket_directory(tmp_path / "sandbox-uds")


def test_socket_directory_path_must_be_absolute_new_and_not_a_link(tmp_path, monkeypatch, sandbox_is_me):
    from pathlib import Path

    link = tmp_path / "link"
    link.symlink_to(tmp_path / "absent")
    monkeypatch.chdir(tmp_path)
    for path in (Path("relative-uds"), link, tmp_path):
        with pytest.raises(IsolationUnavailable, match="must be new and absolute"):
            prepare_runner_socket_directory(path)
    assert not (tmp_path / "relative-uds").exists()
    assert not (tmp_path / "absent").exists()


def test_socket_directory_parent_must_be_a_real_directory(tmp_path, sandbox_is_me):
    real_parent = tmp_path / "parent"
    real_parent.mkdir()
    linked_parent = tmp_path / "linked-parent"
    linked_parent.symlink_to(real_parent)
    regular_file = tmp_path / "file"
    regular_file.write_text("")
    for path in (linked_parent / "uds", tmp_path / "absent" / "uds", regular_file / "uds"):
        with pytest.raises(IsolationUnavailable, match="parent is invalid"):
            prepare_runner_socket_directory(path)
    assert list(real_parent.iterdir()) == []


def test_socket_directory_left_behind_is_removed_when_chmod_fails(tmp_path, monkeypatch, sandbox_is_me):
    from pathlib import Path

    def denied(self, mode):
        raise PermissionError("chmod denied")

    monkeypatch.setattr(Path, "chmod", denied)
    directory = tmp_path / "sandbox-uds"
    with pytest.raises(IsolationUnavailable, match="Cannot provision sandbox-owned socket directory"):
        prepare_runner_socket_directory(directory)
    assert not directory.exists()


@pytest.mark.parametrize("variable", ["PATH=/usr/bin", "HOME=/tmp", "LANG=C.UTF-8", "TZ=UTC",
                                      "path=/usr/bin", "PATH=/a=/b", "TZ="])
def test_runner_image_accepts_each_approved_variable(variable):
    assert verify_runner_image_config({"config": {"Env": [variable], "User": "65534:65534"}}) is True


def test_runner_image_without_environment_or_with_empty_declarations_is_accepted():
    assert verify_runner_image_config({"config": {"User": "65534:65534"}}) is True
    assert verify_runner_image_config({"config": {"Env": [], "Volumes": {}, "ExposedPorts": {},
                                                  "User": "65534:65534"}}) is True
    assert verify_runner_image_config({"config": {"Env": [], "Volumes": None, "ExposedPorts": None,
                                                  "User": "65534:65534"}}) is True


@pytest.mark.parametrize("config,reason", [
    (None, "image config is invalid"),
    ([{"config": {}}], "image config is invalid"),
    ({}, "settings are missing"),
    ({"config": None}, "settings are missing"),
    ({"config": ["Env"]}, "settings are missing"),
    ({"config": {"Env": "PATH=/usr/bin", "User": "65534:65534"}}, "unapproved variables"),
    ({"config": {"Env": [["PATH=/usr/bin"]], "User": "65534:65534"}}, "unapproved variables"),
    ({"config": {"Env": ["PATH"], "User": "65534:65534"}}, "unapproved variables"),
    ({"config": {"Env": ["PATH=/usr/bin", "AWS_SECRET_ACCESS_KEY=x"], "User": "65534:65534"}},
     "unapproved variables"),
    ({"config": {"Env": ["PATHX=/usr/bin"], "User": "65534:65534"}}, "unapproved variables"),
    ({"config": {"Env": ["XPATH=/usr/bin"], "User": "65534:65534"}}, "unapproved variables"),
    ({"config": {"Env": [], "Volumes": {"/data": {}}, "User": "65534:65534"}}, "forbidden volumes or ports"),
    ({"config": {"Env": [], "ExposedPorts": {"80/tcp": {}}, "User": "65534:65534"}},
     "forbidden volumes or ports"),
    ({"config": {"Env": []}}, "must declare the sandbox identity"),
    ({"config": {"Env": [], "User": "65534:65535"}}, "must declare the sandbox identity"),
])
def test_runner_image_config_rejections_name_their_reason(config, reason):
    with pytest.raises(IsolationUnavailable, match=reason):
        verify_runner_image_config(config)
