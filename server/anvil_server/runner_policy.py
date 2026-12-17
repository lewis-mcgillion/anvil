"""Fail-closed requirements for an isolated re-execution container."""

from __future__ import annotations

import re
import asyncio
import os
import signal
import tempfile
import json
from pathlib import Path
import stat
from dataclasses import dataclass


class IsolationUnavailable(RuntimeError):
    pass


# The sandbox identity: the user the runner container runs as and the owner of
# its supervisor socket and socket directory. Production uses 65534:65534
# (nobody), which needs root to chown to. Tests that run a synthetic runner as
# an unprivileged user set these to their own identity so the real ownership
# path still runs; nothing reads them from the environment or configuration.
SANDBOX_UID = 65534
SANDBOX_GID = 65534


def prepare_runner_socket_directory(path: Path) -> None:
    if not path.is_absolute() or path.is_symlink() or path.exists():
        raise IsolationUnavailable("Runner socket directory path must be new and absolute")
    if path.parent.is_symlink() or not path.parent.is_dir():
        raise IsolationUnavailable("Runner socket directory parent is invalid")
    try:
        path.mkdir(mode=0o700)
        os.chown(path, SANDBOX_UID, SANDBOX_GID)
        path.chmod(0o700)
    except OSError as error:
        try:
            path.rmdir()
        except OSError:
            pass
        raise IsolationUnavailable("Cannot provision sandbox-owned socket directory") from error
    if path.stat().st_uid != SANDBOX_UID or path.stat().st_gid != SANDBOX_GID:
        raise IsolationUnavailable("Sandbox socket ownership verification failed")


def verify_runner_image_config(config: dict) -> bool:
    if not isinstance(config, dict):
        raise IsolationUnavailable("Runner OCI image config is invalid")
    settings = config.get("config")
    if not isinstance(settings, dict):
        raise IsolationUnavailable("Runner OCI image settings are missing")
    variables = settings.get("Env", [])
    if not isinstance(variables, list) or any(
        not isinstance(variable, str) or "=" not in variable
        or variable.split("=", 1)[0].upper() not in {"PATH", "HOME", "LANG", "TZ"}
        for variable in variables
    ):
        raise IsolationUnavailable("Runner image environment contains unapproved variables")
    if settings.get("Volumes") or settings.get("ExposedPorts"):
        raise IsolationUnavailable("Runner image declares forbidden volumes or ports")
    if settings.get("User") != f"{SANDBOX_UID}:{SANDBOX_GID}":
        raise IsolationUnavailable("Runner image must declare the sandbox identity")
    return True


async def verify_local_runner_image(launch: "RunnerLaunch", *, timeout_seconds: float = 10) -> None:
    launch.validate()
    if timeout_seconds <= 0:
        raise IsolationUnavailable("Runner image verification timeout must be positive")
    try:
        process = await asyncio.create_subprocess_exec(
            "docker", "image", "inspect", launch.image,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            env={"PATH": os.defpath},
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout_seconds)
        except BaseException:
            process.kill()
            await process.wait()
            raise
        if process.returncode != 0 or len(output) > 262_144:
            raise IsolationUnavailable("Runner image inspection failed")
        images = json.loads(output)
        if not isinstance(images, list) or len(images) != 1 or not isinstance(images[0], dict):
            raise IsolationUnavailable("Runner image inspection returned invalid metadata")
        image = images[0]
        if launch.image not in image.get("RepoDigests", []):
            raise IsolationUnavailable("Runner image digest is not verified locally")
        verify_runner_image_config({"config": image.get("Config")})
    except (OSError, ValueError, asyncio.TimeoutError) as error:
        raise IsolationUnavailable("Runner image verification unavailable") from error


@dataclass(frozen=True)
class RunnerLaunch:
    image: str
    network_disabled: bool
    read_only_root: bool
    no_new_privileges: bool
    drop_all_capabilities: bool
    seccomp_enforced: bool
    uds_only: bool
    host_mounts: tuple[str, ...] = ()
    inherited_secrets: tuple[str, ...] = ()
    image_environment_verified: bool = False

    def validate(self) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9._/-]*@sha256:[0-9a-f]{64}", self.image):
            raise IsolationUnavailable("Runner requires an immutable image digest")
        if not all((self.network_disabled, self.read_only_root, self.no_new_privileges,
                    self.drop_all_capabilities, self.seccomp_enforced, self.uds_only)):
            raise IsolationUnavailable("Runner isolation controls are unavailable")
        if self.host_mounts or self.inherited_secrets:
            raise IsolationUnavailable("Runner must not inherit host mounts or secrets")
        if self.image_environment_verified is not True:
            raise IsolationUnavailable("Runner image environment must be verified secret-free")


def container_arguments(launch: RunnerLaunch, socket_directory: Path, seccomp_profile: Path) -> tuple[str, ...]:
    launch.validate()
    for path in (socket_directory, seccomp_profile):
        if not path.is_absolute() or path.is_symlink():
            raise IsolationUnavailable("Runner isolation paths must be absolute and non-symlinked")
    if not socket_directory.is_dir() or not seccomp_profile.is_file():
        raise IsolationUnavailable("Runner socket directory and seccomp profile must exist")
    if socket_directory.stat().st_mode & 0o022 or seccomp_profile.stat().st_mode & 0o022:
        raise IsolationUnavailable("Runner isolation paths must not be group/world writable")
    try:
        profile = json.loads(seccomp_profile.read_text())
    except (OSError, UnicodeError, ValueError) as error:
        raise IsolationUnavailable("Runner seccomp policy is unreadable or invalid") from error
    if not isinstance(profile, dict) or profile.get("defaultAction") not in ("SCMP_ACT_ERRNO", "SCMP_ACT_KILL", "SCMP_ACT_KILL_PROCESS", "SCMP_ACT_KILL_THREAD"):
        raise IsolationUnavailable("Runner seccomp policy must deny syscalls by default")
    rules = profile.get("syscalls", [])
    if not isinstance(rules, list) or any(
        not isinstance(rule, dict)
        or not isinstance(rule.get("names"), list) or not rule["names"]
        or not all(isinstance(name, str) and name for name in rule["names"])
        or rule.get("action") not in {"SCMP_ACT_ALLOW", "SCMP_ACT_ERRNO", "SCMP_ACT_KILL",
                                     "SCMP_ACT_KILL_PROCESS", "SCMP_ACT_KILL_THREAD", "SCMP_ACT_TRAP",
                                     "SCMP_ACT_LOG", "SCMP_ACT_NOTIFY", "SCMP_ACT_TRACE"}
        or rule.get("action") == "SCMP_ACT_ALLOW" and any(
            name in {"mount", "umount2", "ptrace", "bpf", "setns", "unshare", "keyctl"}
            for name in rule["names"]
        ) for rule in rules
    ):
        raise IsolationUnavailable("Runner seccomp profile allows forbidden privileged syscalls")
    socket_path = socket_directory / "supervisor.sock"
    if socket_path.is_symlink() or not socket_path.exists() or not stat.S_ISSOCK(socket_path.stat().st_mode):
        raise IsolationUnavailable("Runner supervisor socket is missing")
    if socket_directory.stat().st_uid != SANDBOX_UID or socket_path.stat().st_uid != SANDBOX_UID:
        raise IsolationUnavailable("Runner socket must be owned by the sandbox identity")
    if not socket_directory.stat().st_mode & stat.S_IXUSR or not socket_path.stat().st_mode & stat.S_IWUSR:
        raise IsolationUnavailable("Runner socket must be accessible to the sandbox identity")
    return (
        "docker", "run", "--rm", "--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
        # Docker gives every container its own PID and UTS namespaces and
        # rejects `private` for them; only IPC and cgroup need asking for.
        "--ipc=private", "--cgroupns=private",
        "--env=PATH=/usr/bin:/bin",
        "--security-opt=no-new-privileges", f"--security-opt=seccomp={seccomp_profile}",
        "--pids-limit=64", "--memory=512m", "--cpus=1", f"--user={SANDBOX_UID}:{SANDBOX_GID}",
        "--ulimit=nofile=64:64", "--ulimit=core=0:0",
        "--env=HOME=/tmp", "--tmpfs=/tmp:rw,noexec,nosuid,size=16m",
        f"--mount=type=bind,src={socket_directory},dst=/run/anvil,readonly",
        launch.image,
    )


async def supervise_container(
    launch: RunnerLaunch, socket_directory: Path, seccomp_profile: Path, *, timeout_seconds: float = 60
) -> int:
    if timeout_seconds <= 0:
        raise IsolationUnavailable("Runner timeout must be positive")
    arguments = container_arguments(launch, socket_directory, seccomp_profile)
    with tempfile.TemporaryDirectory(prefix="anvil-runner-") as temporary_directory:
        container_id_file = Path(temporary_directory) / "container-id"
        command = (*arguments[:2], f"--cidfile={container_id_file}", *arguments[2:])
        try:
            process = await asyncio.create_subprocess_exec(
                *command, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL, env={"PATH": os.defpath}, start_new_session=True,
            )
        except OSError as error:
            raise IsolationUnavailable("Container runtime is unavailable") from error
        try:
            try:
                return_code = await asyncio.wait_for(process.wait(), timeout_seconds)
                if return_code != 0:
                    raise IsolationUnavailable(f"Runner container exited unsuccessfully ({return_code})")
                return return_code
            except asyncio.TimeoutError as error:
                raise IsolationUnavailable("Runner execution timed out") from error
        finally:
            cleanup_task = asyncio.create_task(
                asyncio.wait_for(_reclaim_container(process, container_id_file), timeout=10)
            )
            try:
                while not cleanup_task.done():
                    try:
                        await asyncio.shield(cleanup_task)
                    except asyncio.CancelledError:
                        if cleanup_task.done():
                            break
                await cleanup_task
            except asyncio.TimeoutError as error:
                raise IsolationUnavailable("Runner container cleanup exceeded 10 seconds") from error


async def _reclaim_container(process: asyncio.subprocess.Process, container_id_file: Path) -> None:
    if process.returncode is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    await process.wait()
    if not container_id_file.exists():
        return
    container_id = container_id_file.read_text().strip()
    if not re.fullmatch(r"[0-9a-f]{64}", container_id):
        raise IsolationUnavailable("Runner container ID is invalid; cleanup cannot be verified")
    # `docker run --rm` may already be removing a container that exited, and
    # `docker rm` fails until it is gone. It is reclaimed once it is not listed.
    while (await _docker("rm", "--force", container_id))[0] != 0:
        status, listed = await _docker("ps", "--all", "--quiet", "--no-trunc",
                                       "--filter", f"id={container_id}")
        if status != 0:
            raise IsolationUnavailable("Runner container cleanup failed")
        if not listed.strip():
            return
        await asyncio.sleep(0.1)


async def _docker(*arguments: str) -> tuple[int, bytes]:
    try:
        process = await asyncio.create_subprocess_exec(
            "docker", *arguments,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env={"PATH": os.defpath},
        )
        output, _ = await process.communicate()
    except OSError as error:
        raise IsolationUnavailable("Runner container cleanup unavailable") from error
    return process.returncode, output
