import asyncio
import base64
import errno
import os
import re
import shlex
import time
from logging import INFO, NOTSET, getLogger
from pathlib import Path, PureWindowsPath
from typing import Any, Dict, Generator, List, Tuple, Type, Union

import httpx
import tenacity
from inspect_ai.util import (
    ExecResult,
    OutputLimitExceededError,
    SandboxConnection,
    SandboxEnvironment,
    SandboxEnvironmentConfigType,
    SandboxEnvironmentLimits,
    SandboxUserUnsupportedError,
    concurrency,
    sandboxenv,
    trace_action,
)
from pydantic import BaseModel
from typing_extensions import override

from proxmoxsandbox._impl.agent_commands import AgentCommands
from proxmoxsandbox._impl.async_proxmox import AsyncProxmoxAPI
from proxmoxsandbox._impl.deadline import (
    CLEANUP_WAIT_SECONDS,
    remaining_budget,
    within_budget,
)
from proxmoxsandbox._impl.infra_commands import InfraCommands, ProxmoxTarget
from proxmoxsandbox._impl.iso_write import IsoWriter
from proxmoxsandbox._impl.qemu_commands import QemuCommands
from proxmoxsandbox._impl.qga_responses import ExecStatus, GuestAgentTamperError
from proxmoxsandbox._impl.sdn_commands import IpamMapping, is_ephemeral_zone
from proxmoxsandbox._proxmox_pool import ProxmoxPoolABC, QueueBasedProxmoxPool
from proxmoxsandbox.schema import (
    OsType,
    ProxmoxInstanceConfig,
    ProxmoxSandboxEnvironmentConfig,
    VmConfig,
)

# Above this many raw stdin bytes, exec() writes stdin to a file and redirects
# from it instead of inlining base64 into the shell script — see exec() below.
# Empirically ~34 KiB raw stdin saturates the script-write API limit (see exec
# for derivation); 30 KiB leaves a little headroom for env/cwd/etc. overhead.
_INLINE_STDIN_LIMIT = 30 * 1024

# Chunk raw writes so the base64-encoded content stays under PVE's 61440-char
# file-write `content` cap (see the exec-stdin note in exec()): 40 KiB raw is
# ~54 KiB base64, comfortably under.
_WRITE_CHUNK_SIZE = 40 * 1024

_IN_GUEST_KILL_GRACE = 5

# PVE rejects an agent/file-read with `count` above this ("value must have a
# maximum value of 16777216"), so every read count must be clamped to it —
# including ones derived from Inspect limits, which callers can raise above it.
# sandbox_service() raises MAX_EXEC_OUTPUT_SIZE to 150 MiB for every request
# read (override_max_exec_output_size), which used to 400 on each poll.
_PVE_FILE_READ_MAX = 16 * 1024**2
_PVE_FILE_READ_MAX_STR = "16 MiB"

# read_file/write_file with a `user` run these as root: `sh -c SCRIPT sh USER
# COMMAND`. `su` drops to USER only for COMMAND, the one step that touches the
# caller's path, so the kernel applies that user's permissions to it (through
# symlinks too). No `-l`, and `-s /bin/sh`: a login shell would run the user's
# profile, change directory, and refuse an account whose shell is nologin.
# `id -un` accepts a name or a uid.
_NO_SU_RC = 95
_NO_SUCH_USER_RC = 96
_AS_USER_PRELUDE = (
    f"command -v su >/dev/null 2>&1 || exit {_NO_SU_RC}\n"
    f'name=$(id -un -- "$1" 2>/dev/null) || exit {_NO_SUCH_USER_RC}\n'
)
_WRITE_AS_USER_SCRIPT = _AS_USER_PRELUDE + 'exec su -s /bin/sh "$name" -c "$2"\n'
# The output lands in a file only root can read or replace, and its path is
# printed. Not exec()'s stdout: that is decoded as text and capped lower.
_READ_AS_USER_SCRIPT = _AS_USER_PRELUDE + (
    "out=$(mktemp) || exit 1\n"
    'su -s /bin/sh "$name" -c "$2" >"$out" && printf %s "$out" && exit 0\n'
    "rc=$?\n"
    'rm -f -- "$out"\n'
    'exit "$rc"\n'
)


def _split_chunks(
    data: bytes, size: int = _WRITE_CHUNK_SIZE
) -> Tuple[List[bytes], int]:
    chunks = [data[i : i + size] for i in range(0, len(data), size)]
    return chunks, len(str(len(chunks) - 1))


# Poll past the in-guest `timeout -k {_IN_GUEST_KILL_GRACE}s` SIGKILL (at timeout+5s)
# so we observe the real exit instead of catching the command mid-shutdown.
_EXEC_POLL_GRACE_SECONDS = _IN_GUEST_KILL_GRACE + 3

# Keep untimed commands bounded on the host; adding a guest-side timeout
# would require flags absent from BusyBox and could kill legitimate long work.
_EXEC_UNTIMED_WAIT_SECONDS = 4 * 60 * 60

# Shared communication allowance accommodates intermittent Windows QGA failures.
_EXEC_AGENT_BUDGET_SECONDS = 180

# Poll backoff is capped so a finished command is noticed within this, and so
# the deadlines above are honoured to within it.
_EXEC_POLL_MAX_INTERVAL_SECONDS = 30


def _exec_untimed_wait() -> int:
    seconds = int(
        os.environ.get("PROXMOX_EXEC_UNTIMED_WAIT_SECONDS", _EXEC_UNTIMED_WAIT_SECONDS)
    )
    if seconds <= 0:
        raise ValueError("PROXMOX_EXEC_UNTIMED_WAIT_SECONDS must be positive")
    return seconds


def _status_returncode(status: ExecStatus, *, windows: bool = False) -> int:
    if status.exitcode is not None:
        return status.exitcode
    if status.signal:
        if windows:
            return status.signal if status.signal < 2**31 else status.signal - 2**32
        return 128 + status.signal
    return 1


class ReturnCodeNotWritten(Exception):
    """The exec wrapper exited without writing its returncode file."""


@sandboxenv(name="proxmox")
class ProxmoxSandboxEnvironment(SandboxEnvironment):
    """An Inspect sandbox environment for Proxmox virtual machines."""

    logger = getLogger(__name__)

    TRACE_NAME = "proxmox_sandbox_environment"

    proxmox_pool: Type[ProxmoxPoolABC] = QueueBasedProxmoxPool

    # Instance variables
    infra_commands: InfraCommands
    agent_commands: AgentCommands
    qemu_commands: QemuCommands
    all_ipam_mappings: Tuple[IpamMapping, ...]
    vm_id: int
    name: str
    all_vms: dict[int, VmConfig]
    sdn_zone_id: str | None
    # Multi-instance pool fields
    instance: ProxmoxInstanceConfig | None
    pool_id: str | None
    # OS type for Windows support
    os_type: OsType | None
    # Set to True after the ISO write_file fast path fails on this VM.
    # Subsequent large writes go straight to chunked QGA instead of paying
    # the ~3 s of ISO build+upload+attach before falling back.
    _iso_fast_path_disabled: bool
    # Serialises concurrent ISO writes to this VM: they share the single
    # cold-added sata5 slot and would clobber each other's media-change.
    _iso_write_lock: asyncio.Lock

    def __init__(
        self,
        *,
        infra_commands: InfraCommands,
        agent_commands: AgentCommands,
        ipam_mappings: Tuple[IpamMapping, ...],
        vm_id: int,
        name: str,
        all_vms: dict[int, VmConfig],
        sdn_zone_id: str | None,
        instance: ProxmoxInstanceConfig | None = None,
        pool_id: str | None = None,
        os_type: OsType | None = None,
    ):
        self.infra_commands = infra_commands
        self.agent_commands = agent_commands
        self.qemu_commands = infra_commands.qemu_commands
        self.all_ipam_mappings = ipam_mappings
        self.vm_id = vm_id
        self.name = name
        self.all_vms = all_vms
        self.sdn_zone_id = sdn_zone_id
        self.instance = instance
        self.pool_id = pool_id
        self.os_type = os_type
        self._iso_fast_path_disabled = False
        self._iso_write_lock = asyncio.Lock()

    # originally from k8s sandbox
    def _pipe_user_input(self, stdin: str | bytes) -> str:
        # Encode the user-provided input as base64 for 2 reasons:
        # 1. To avoid issues with special characters (e.g. new lines) in the input.
        # 2. To support binary input (e.g. null byte).
        stdin_b64 = base64.b64encode(
            stdin if isinstance(stdin, bytes) else stdin.encode("utf-8")
        ).decode("ascii")
        # The below comment may or may not be relevant to this sandbox provider.
        # Pipe user input. Simply writing it to the shell's stdin after a command e.g.
        # `cat` results in `cat` blocking indefinitely as there is no way to close the
        # stdin stream in v4.channel.k8s.io.
        return f"echo '{stdin_b64}' | base64 -d | "

    # originally from k8s sandbox
    def _prefix_timeout(self, timeout: int | None) -> str:
        if timeout is None:
            return ""
        # Enforce timeout using `timeout`. Cannot enforce this on the client side
        # (requires terminating the remote process).
        # `-k 5s` sends SIGKILL after grace period in case user command doesn't respect
        # SIGTERM.
        return f"timeout -k {_IN_GUEST_KILL_GRACE}s {timeout}s "

    def _is_windows(self) -> bool:
        """Check if this VM is running Windows based on os_type."""
        if self.os_type is None:
            return False
        # Windows os_types: w2k, w2k3, w2k8, win10, win11, win7, win8, wvista, wxp
        return self.os_type.startswith("w")

    def _build_batch_script(
        self,
        tmp_start: str,
        command: List[str],
        stdin: str | bytes | None,
        cwd: str | None,
        env: dict[str, str],
        user: str | None,
        timeout: int | None,
    ) -> str:
        """Build a batch script for Windows VMs."""
        lines = ["@echo off"]

        # Remove old output files
        lines.append(f'del /f /q "{tmp_start}script.stdout" 2>nul')
        lines.append(f'del /f /q "{tmp_start}script.stderr" 2>nul')
        lines.append(f'del /f /q "{tmp_start}script.returncode" 2>nul')

        # Set environment variables
        for key, value in env.items():
            # Escape special batch characters
            escaped_value = value.replace("%", "%%").replace("^", "^^")
            lines.append(f'set "{key}={escaped_value}"')

        # Change directory if specified
        if cwd is not None:
            lines.append(f'cd /d "{cwd}"')

        # Build the command - escape for batch
        escaped_args = []
        for arg in command:
            # Escape special characters for cmd.exe
            escaped_arg = (
                arg.replace("^", "^^")
                .replace("&", "^&")
                .replace("|", "^|")
                .replace("<", "^<")
                .replace(">", "^>")
            )
            if " " in arg or '"' in arg:
                escaped_arg = f'"{escaped_arg}"'
            escaped_args.append(escaped_arg)
        cmd_str = " ".join(escaped_args)

        # Execute command with output redirection
        # Note: stdin piping in batch is limited, skip for now
        lines.append(
            f'{cmd_str} > "{tmp_start}script.stdout" 2> "{tmp_start}script.stderr"'
        )
        lines.append(f'echo %ERRORLEVEL% > "{tmp_start}script.returncode"')

        return "\r\n".join(lines)

    # originally from k8s sandbox
    # TODO extract this to its own module and unit test it locally
    def _build_shell_script(
        self,
        tmp_start: str,
        command: List[str],
        stdin: str | bytes | None,
        cwd: str | None,
        env: dict[str, str],
        user: str | None,
        timeout: int | None,
        stdin_file: str | None = None,
    ) -> str:
        def generate() -> Generator[str, None, None]:
            if user is not None:
                yield f"su -l {shlex.quote(user)} << 'EOF{tmp_start}EOF'\n"
            # The rest of the script gets quoted in a heredoc if we had to use su
            if cwd is not None:
                yield f"cd {shlex.quote(cwd)} || exit $?\n"
            for key, value in env.items():
                yield f"export {shlex.quote(key)}={shlex.quote(value)}\n"
            # Make the launch idempotent. agent/exec is retried on transient
            # errors, so the same script can be launched more than once for this
            # tmp_start. flock keyed on the temp path lets exactly one launch run
            # the command and write the outputs; any duplicate blocks until that
            # one finishes, so whichever pid we end up polling reads a consistent
            # result and the command runs once. fd 9 (single digit) works in
            # dash, which is /bin/sh on the default image.
            stdin_prefix = self._pipe_user_input(stdin) if stdin is not None else ""
            cmd_line = f"{self._prefix_timeout(timeout)}{shlex.join(command)}"
            if stdin_file is not None:
                cmd_line += f" <{shlex.quote(stdin_file)}"
            yield f"exec 9>{tmp_start}script.lock\n"
            yield "if flock -n 9; then\n"
            yield (
                f"  rm -f {tmp_start}script.stdout {tmp_start}script.stderr"
                f" {tmp_start}script.returncode\n"
            )
            yield (
                f"  {stdin_prefix}{cmd_line}"
                f" >{tmp_start}script.stdout 2>{tmp_start}script.stderr\n"
                f'  echo -n "$?" > {tmp_start}script.returncode\n'
                "  sync\n"
            )
            yield "else\n"
            yield "  flock 9\n"  # duplicate launch: wait for the real one
            yield "fi\n"
            if user is not None:
                yield f"EOF{tmp_start}EOF\n"

        return "".join(generate())

    @staticmethod
    async def ensure_vms(
        infra_commands: InfraCommands, config: ProxmoxSandboxEnvironmentConfig
    ) -> None:
        built_in_names = set()
        for vm_config in config.vms_config:
            if vm_config.vm_source_config.built_in is not None:
                built_in_names.add(vm_config.vm_source_config.built_in)
        for built_in_name in built_in_names:
            await infra_commands.built_in_vm.ensure_exists(built_in_name)

    @classmethod
    @override
    def config_files(cls) -> List[str]:
        return []

    @classmethod
    @override
    def default_concurrency(cls) -> int | None:
        """Return the default concurrency limit from the pool implementation.

        Returns:
            Maximum number of concurrent samples, or None for unlimited.
        """
        return cls.proxmox_pool.default_concurrency()

    @classmethod
    def _init_package_log_level(cls) -> None:
        """Set the package logger to INFO, or the root's level if lower.

        Must run after Inspect's `init_logger`; extensions are imported
        earlier, during `platform_init()`, when the root is still at its
        default.
        """
        if getLogger("proxmoxsandbox").level == NOTSET:
            getLogger("proxmoxsandbox").setLevel(
                min(INFO, getLogger().getEffectiveLevel())
            )

    @classmethod
    @override
    async def task_init(
        cls, task_name: str, config: SandboxEnvironmentConfigType | None
    ) -> None:
        cls._init_package_log_level()
        # Pool creation only depends on infrastructure config (PROXMOX_CONFIG_FILE),
        # not on eval-specific config. Config may be None when the task delegates
        # per-sample config to sample_init.
        await cls.create_proxmox_instance_pools()

    @classmethod
    async def create_proxmox_instance_pools(cls) -> None:
        """Initialize the Proxmox instance pools using the configured pool class."""
        await cls.proxmox_pool.initialize()

    @classmethod
    @override
    async def sample_init(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        metadata: dict[str, str],
    ) -> dict[str, SandboxEnvironment]:
        if config is None:
            config = ProxmoxSandboxEnvironmentConfig()
        if not isinstance(config, ProxmoxSandboxEnvironmentConfig):
            raise ValueError("config must be a ProxmoxSandboxEnvironmentConfig")

        # Get the pool_id for this specific sample
        pool_id = config.instance_pool_id

        # ACQUIRE instance from pool (blocks if all in use)
        instance = await cls.proxmox_pool.acquire_instance(pool_id)

        # The frozen config's host/port/node are env-var defaults, not the
        # acquired instance, so they misattribute pooled samples. Log the real
        # instance so a sample can be attributed to a Proxmox server.
        cls.logger.info(
            f"Acquired instance {instance.instance_id} from pool '{pool_id}': "
            f"host={instance.host} port={instance.port} node={instance.node}"
        )

        try:
            async_proxmox_api = AsyncProxmoxAPI.from_instance_config(instance)

            target = ProxmoxTarget(
                host=instance.host, port=instance.port, node=instance.node
            )
            try:
                infra_commands = InfraCommands.get_instance(target)
            except LookupError:
                infra_commands = InfraCommands.build(
                    async_proxmox_api, instance.node, instance.image_storage
                )
                InfraCommands.set_instance(target, infra_commands)

            # The pool guarantees one sample per instance at a time, so any
            # leftover provider-managed VNETs or inspect-tagged VMs here are
            # orphans from a previous sample whose init failed or whose cleanup
            # didn't run. User pre-existing VNETs are ignored by this check.
            # A pre-clean that cannot finish fails this sample.
            await cls._ensure_instance_clean(infra_commands, instance.instance_id)

            task_name_start = re.sub("[^a-zA-Z0-9]", "x", task_name[:3].lower())

            proxmox_ids_start = await infra_commands.find_proxmox_ids_start(
                task_name_start
            )

            # Ensure built-in VM templates exist on this instance
            await ProxmoxSandboxEnvironment.ensure_vms(
                infra_commands=infra_commands, config=config
            )

            async with concurrency(f"proxmox-{instance.host}", 1):
                (
                    vm_configs_with_ids,
                    sdn_zone_id,
                    ipam_mappings,
                ) = await infra_commands.create_sdn_and_vms(proxmox_ids_start, config)

            sandboxes: Dict[str, SandboxEnvironment] = {}

            agent_commands = AgentCommands(
                async_proxmox=infra_commands.async_proxmox, node=instance.node
            )

            all_vms = dict(vm_configs_with_ids)
            for vm_id, vm_config in vm_configs_with_ids:
                vm_sandbox_environment = ProxmoxSandboxEnvironment(
                    infra_commands=infra_commands,
                    agent_commands=agent_commands,
                    ipam_mappings=ipam_mappings,
                    vm_id=vm_id,
                    name=vm_config.name,
                    all_vms=all_vms,
                    sdn_zone_id=sdn_zone_id,
                    instance=instance,
                    pool_id=pool_id,
                    os_type=vm_config.os_type,
                )
                # The first sandbox VM is also Inspect's "default". Config
                # validation guarantees there is one and that no later VM took
                # the name.
                if vm_config.is_sandbox:
                    sandboxes[vm_config.name] = vm_sandbox_environment
                    if "default" not in sandboxes:
                        sandboxes["default"] = vm_sandbox_environment

            # borrowed from k8s provider
            def reorder_default_first(
                sandboxes: dict[str, SandboxEnvironment],
            ) -> dict[str, SandboxEnvironment]:
                # Inspect expects the default sandbox to be the first
                # sandbox in the dict.
                if "default" in sandboxes:
                    default = sandboxes.pop("default")
                    return {"default": default, **sandboxes}
                return sandboxes

            return reorder_default_first(sandboxes)

        except Exception as e:
            # No teardown here: Inspect only tells us whether the user wants
            # cleanup via task_cleanup(cleanup=...), so whatever got created
            # stays up (still tracked) for task_cleanup to sweep, or for the
            # user to poke at under --no-sandbox-cleanup. The next sample to
            # acquire this instance pre-cleans it in _ensure_instance_clean,
            # and fails there (releasing the instance again) if it cannot.
            cls.logger.info(
                f"sample_init failed on instance {instance.instance_id}: {e}. "
                f"Leaving any partial infrastructure for task_cleanup; "
                f"releasing instance back to pool '{pool_id}'"
            )
            await cls.proxmox_pool.release_instance(pool_id, instance)
            raise

    @classmethod
    async def _ensure_instance_clean(
        cls, infra_commands: InfraCommands, instance_id: str
    ) -> None:
        """Ensure instance has no leftover provider-managed VNETs or VMs.

        Only VNETs in zones matching the provider's ephemeral-zone naming
        convention, and non-template VMs tagged `inspect`, are considered
        leftovers. Pre-existing user VNETs (referenced via sdn_config=None)
        and the static `inspvm*` SDN are deliberately ignored — they are
        expected to persist across samples.

        Raises if the instance cannot be checked or cleaned. Carrying on
        would not necessarily fail: a new sample gets fresh IDs, so it can
        come up next to the leftovers and leave both sets of VMs running.
        """
        vnets = await infra_commands.sdn_commands.read_all_vnets()
        leftover_vnets = [
            v for v in vnets if "zone" in v and is_ephemeral_zone(v["zone"])
        ]
        vms = await infra_commands.qemu_commands.list_vms()
        leftover_vms = [v for v in vms if QemuCommands.vm_is_inspect(v, template=False)]

        if leftover_vnets or leftover_vms:
            cls.logger.warning(
                f"Instance {instance_id} has {len(leftover_vnets)} "
                f"leftover provider-managed VNETs and {len(leftover_vms)} "
                f"leftover VMs! Cleaning up before proceeding..."
            )
            await infra_commands.cleanup_no_id(skip_confirmation=True)
            cls.logger.info(f"Pre-cleaned instance {instance_id}")

    @classmethod
    @override
    async def sample_cleanup(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        environments: Dict[str, SandboxEnvironment],
        interrupted: bool,
    ) -> None:
        # Get instance and pool_id from first environment (for returning to pool)
        any_vm_sandbox_environment: ProxmoxSandboxEnvironment | None = None
        instance: ProxmoxInstanceConfig | None = None
        pool_id: str | None = None

        for env in environments.values():
            if isinstance(env, ProxmoxSandboxEnvironment):
                # we only need a single VM sandbox to have enough information
                # to tear them all down
                any_vm_sandbox_environment = env
                instance = env.instance
                pool_id = env.pool_id
                break

        cleanup_succeeded = False
        try:
            if any_vm_sandbox_environment is not None and not interrupted:
                await any_vm_sandbox_environment.infra_commands.delete_sdn_and_vms(
                    sdn_zone_id=any_vm_sandbox_environment.sdn_zone_id,
                    ipam_mappings=any_vm_sandbox_environment.all_ipam_mappings,
                    vms=any_vm_sandbox_environment.all_vms,
                )
                any_vm_sandbox_environment.infra_commands.deregister_resources(
                    vm_ids=any_vm_sandbox_environment.all_vms.keys(),
                    sdn_zone_id=any_vm_sandbox_environment.sdn_zone_id,
                    ipam_mappings=any_vm_sandbox_environment.all_ipam_mappings,
                )
                cleanup_succeeded = True
                instance_id = instance.instance_id if instance else "unknown"
                cls.logger.info(
                    f"Successfully cleaned up VMs for instance {instance_id}"
                )
            elif interrupted:
                # Interrupted samples skip cleanup; task_cleanup will
                # sweep orphaned resources via InfraCommands tracking.
                cleanup_succeeded = True
        except Exception as ex:
            instance_id = instance.instance_id if instance else "unknown"
            cls.logger.error(f"Cleanup failed for instance {instance_id}: {ex}")
            raise
        finally:
            # Only return instances to the pool after successful cleanup.
            # Dirty instances would cause the next sample to fail when it
            # finds leftover VMs. This may exhaust the pool but prevents
            # cascading failures across samples.
            if instance is not None and pool_id is not None:
                if cleanup_succeeded:
                    cls.logger.info(
                        f"Releasing instance {instance.instance_id} "
                        f"from pool '{pool_id}' back to queue"
                    )
                    await cls.proxmox_pool.release_instance(pool_id, instance)
                else:
                    cls.logger.warning(
                        f"NOT releasing instance {instance.instance_id} "
                        f"from pool '{pool_id}' - "
                        f"cleanup failed, instance may be dirty\n"
                        f"instance_id={instance.instance_id}\n"
                        f"host={instance.host}\n"
                        f"port={instance.port}\n"
                        f"node={instance.node}\n"
                        f"pool_id={pool_id}\n"
                        f"cleanup_succeeded={cleanup_succeeded}"
                    )

        return None

    @classmethod
    @override
    async def task_cleanup(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        cleanup: bool,
    ) -> None:
        config_type = type(config).__name__ if config is not None else None
        if isinstance(config, ProxmoxSandboxEnvironmentConfig):
            cls.logger.debug(
                f"task cleanup activated; {cleanup=}; "
                f"config_type={config_type}; "
                f"instance_pool_id={config.instance_pool_id}"
            )
        else:
            cls.logger.debug(
                f"task cleanup activated; {cleanup=}; config_type={config_type}"
            )

        if cleanup:
            # Sweep orphaned resources across all Proxmox instances that
            # were used during this task run.
            for target, infra_commands in InfraCommands._instances.items():
                try:
                    cls.logger.debug(f"task_cleanup for {target}")
                    await infra_commands.task_cleanup()
                except Exception as e:
                    cls.logger.warning(f"task_cleanup failed for {target}: {e}")
        else:
            print(
                "\nCleanup all sandbox releases with: "
                "[blue]inspect sandbox cleanup proxmox[/blue]\n"
            )

    @classmethod
    @override
    async def cli_cleanup(cls, id: str | None) -> None:
        cls._init_package_log_level()
        if id is None:
            await cls.create_proxmox_instance_pools()
            failures: list[str] = []
            for instance in cls.proxmox_pool.all_instances():
                async_proxmox_api = AsyncProxmoxAPI.from_instance_config(instance)
                infra_commands = InfraCommands.build(
                    async_proxmox_api,
                    instance.node,
                    instance.image_storage,
                )
                try:
                    await infra_commands.cleanup_no_id()
                except Exception as e:
                    # Keep going: one bad host should not stop the others
                    # being swept.
                    cls.logger.error(
                        f"cleanup failed on instance {instance.instance_id}: {e}"
                    )
                    failures.append(instance.instance_id)
            if failures:
                raise RuntimeError(
                    f"cleanup left resources behind on instances {failures}"
                )
        else:
            print("\n[red]Cleanup by ID not implemented[/red]\n")

    @classmethod
    @override
    def config_deserialize(cls, config: dict[str, Any]) -> BaseModel:
        return ProxmoxSandboxEnvironmentConfig(**config)

    @override
    async def exec(
        self,
        cmd: List[str],
        input: str | bytes | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        user: str | None = None,
        timeout: int | None = None,
        timeout_retry: bool = True,
        concurrency: bool = False,
    ) -> ExecResult[str]:
        if self.vm_id is None:
            raise ValueError("VM ID is not set")

        is_windows = self._is_windows()

        # Hardcoded path because the QEMU guest agent doesn't expand
        # environment variables like %TEMP%. C:\Windows\Temp always exists.
        if is_windows:
            tmp_start = f"C:\\Windows\\Temp\\{__name__}{time.time_ns()}_"
            self.logger.info(
                f"[WINDOWS_EXEC] Using Windows paths for VM {self.vm_id}, "
                f"os_type={self.os_type}, tmp_start={tmp_start}"
            )
        else:
            tmp_start = f"/tmp/{__name__}{time.time_ns()}_"

        poll_timeout = timeout if timeout is not None else remaining_budget()
        if poll_timeout is None:
            poll_timeout = _exec_untimed_wait()

        @tenacity.retry(
            wait=tenacity.wait_exponential(
                min=0.1, max=_EXEC_POLL_MAX_INTERVAL_SECONDS, exp_base=1.3
            ),
            stop=tenacity.stop_after_delay(poll_timeout + _EXEC_POLL_GRACE_SECONDS),
            retry=tenacity.retry_if_result(lambda x: x is None),
        )
        async def wait_for_exec(
            vm_id: int, exec_response_pid: int
        ) -> ExecStatus | None:
            # Note: get_agent_exec_status can only be called once
            # per PID after the process is complete.
            # Do not, for example, try to debug the value of the get_agent_exec_status
            # call. It will break the running code in this loop.
            exec_status = await self.agent_commands.get_agent_exec_status(
                vm_id=vm_id, pid=exec_response_pid
            )
            return exec_status if exec_status.exited == 1 else None

        stdin_upload: tuple[str, bytes] | None = None
        if is_windows:
            script = self._build_batch_script(
                tmp_start=tmp_start,
                command=cmd,
                stdin=input,
                cwd=cwd,
                env=env or {},
                user=user,
                timeout=timeout,
            )
            script_path = f"{tmp_start}script.bat"
        else:
            # Inlined stdin is base64-encoded into the script, which itself
            # gets base64-encoded into the agent/file-write `content` field.
            # That field is hard-capped at 61440 chars by PVE validation, so
            # stdin > ~34 KiB raw fails (empirically: 32 KiB OK, 45 KiB → HTTP
            # 400 "value may only be 61440 characters long"). At much larger
            # sizes (>~380 KiB raw stdin) the request also exceeds the
            # pveproxy POST cap (512 KiB on PVE 8.4+) and the connection is
            # closed without an HTTP response, surfacing as httpx ReadError('')
            # — that's the failure mode the 1 MiB self_check.test_exec_input_large
            # hits. For larger inputs, write stdin to a separate file (chunked
            # via self.write_file) and have the script redirect from it.
            # See https://forum.proxmox.com/threads/166200 and
            # https://forum.proxmox.com/threads/105556
            stdin_for_script: str | bytes | None = input
            stdin_file: str | None = None
            if input is not None:
                input_bytes = (
                    input if isinstance(input, bytes) else input.encode("utf-8")
                )
                if len(input_bytes) > _INLINE_STDIN_LIMIT:
                    stdin_file = f"{tmp_start}stdin"
                    stdin_upload = (stdin_file, input_bytes)
                    stdin_for_script = None

            script = self._build_shell_script(
                tmp_start=tmp_start,
                command=cmd,
                stdin=stdin_for_script,
                cwd=cwd,
                env=env or {},
                user=user,
                timeout=timeout,
                stdin_file=stdin_file,
            )
            script_path = f"{tmp_start}script.sh"

        # Uploads and result collection share the command's waiting allowance;
        # nested retries must not restart it.
        waiting_allowance = (
            poll_timeout + _EXEC_POLL_GRACE_SECONDS + _EXEC_AGENT_BUDGET_SECONDS
        )
        launched_pid: int | None = None

        async def launch_and_collect() -> ExecResult[str]:
            nonlocal launched_pid
            if stdin_upload is not None:
                await self.write_file(*stdin_upload)
            launch = await self._upload_exec_script(
                script_path, script, is_windows=is_windows
            )
            exec_response_pid = await self.agent_commands.exec_command(
                vm_id=self.vm_id, command=launch
            )
            launched_pid = exec_response_pid
            self.logger.debug(
                f"VM {self.vm_id} exec pid={exec_response_pid}: {cmd[:100]}"
            )

            with trace_action(
                self.logger,
                self.TRACE_NAME,
                f"exec_command {self.vm_id=} {exec_response_pid=}",
            ):
                exec_status = await wait_for_exec(self.vm_id, exec_response_pid)
            if exec_status is None:  # tenacity only returns a non-None result
                raise RuntimeError("exec-status poll returned without a status")

            if exec_status.err_data is not None:
                # QGA stderr comes from the wrapper; command stderr is in its file.
                exec_response = ExecResult(
                    success=False,
                    returncode=_status_returncode(exec_status, windows=is_windows),
                    stdout=exec_status.out_data or "",
                    stderr=exec_status.err_data,
                )
            else:
                # TODO: consider reading all files at once?
                stdout = await self._read_exec_output(f"{tmp_start}script.stdout")
                stderr = await self._read_exec_output(f"{tmp_start}script.stderr")
                try:
                    returncode = await self._read_return_code(tmp_start)
                    exec_response = ExecResult(
                        success=returncode == 0,
                        returncode=returncode,
                        stdout=stdout,
                        stderr=stderr,
                    )
                except ReturnCodeNotWritten:
                    # exec exited but the wrapper never wrote its returncode file:
                    # it was killed before completion.
                    signal_num = exec_status.signal
                    returncode = (
                        _status_returncode(exec_status, windows=is_windows)
                        if signal_num
                        else 137
                    )
                    if signal_num:
                        termination = "exception" if is_windows else "signal"
                        killed_note = (
                            f"proxmox sandbox: command-runner wrapper terminated by "
                            f"{termination} {signal_num} before completion; "
                            f"reporting code {returncode}."
                        )
                    else:
                        killed_note = (
                            "proxmox sandbox: command-runner wrapper terminated "
                            "before writing an exit code (likely killed by the "
                            "command itself)."
                        )
                    exec_response = ExecResult(
                        success=False,
                        returncode=returncode,
                        stdout=stdout,
                        stderr=f"{stderr}\n{killed_note}" if stderr else killed_note,
                    )

            # cleanup - we don't need to wait for the result of this
            if is_windows:
                await self.agent_commands.exec_command(
                    vm_id=self.vm_id,
                    command=["cmd.exe", "/c", f'del /f /q "{tmp_start}*" 2>nul'],
                )
            else:
                await self.agent_commands.exec_command(
                    vm_id=self.vm_id,
                    command=["sh", "-c", f"rm -f {tmp_start}*"],
                )
            return exec_response

        try:
            exec_response = await within_budget(launch_and_collect(), waiting_allowance)
        except tenacity.RetryError as ex:
            untimed_note = (
                " (the wait for an exec without a timeout; see "
                "PROXMOX_EXEC_UNTIMED_WAIT_SECONDS)"
                if timeout is None
                else ""
            )
            raise TimeoutError(
                f"Command did not complete within {poll_timeout}s{untimed_note} "
                f"(+{_EXEC_POLL_GRACE_SECONDS}s guest-agent grace) on VM "
                f"{self.vm_id}, pid {launched_pid}. The QEMU guest "
                f"agent did not report the process as finished. "
                f"Command: {shlex.join(cmd)[:200]}"
            ) from ex
        except TimeoutError as ex:
            raise TimeoutError(
                f"The QEMU guest agent on VM {self.vm_id} did not deliver the result "
                f"of pid {launched_pid} within {waiting_allowance}s ({poll_timeout}s "
                f"timeout + {_EXEC_POLL_GRACE_SECONDS}s grace + "
                f"{_EXEC_AGENT_BUDGET_SECONDS}s agent budget): the agent is stalled "
                f"or tampered. Command: {shlex.join(cmd)[:200]}"
            ) from ex

        if exec_response.returncode == 124:
            raise TimeoutError("Command timed out")

        if len(exec_response.stderr.splitlines()) == 1:
            # if err-data is longer than one line, then part of the script ran,
            # and it didn't fail on the first line, which is characteristic of
            # failing to execute a non-executable file
            if (
                exec_response.returncode == 126
                and "permission denied" in exec_response.stderr.casefold()
            ):
                raise PermissionError("Permission denied executing command")

        return exec_response

    _RETURNCODE_RE = re.compile(r"-?\d{1,10}")

    @tenacity.retry(
        wait=tenacity.wait_exponential(min=0.1, exp_base=1.3),
        stop=tenacity.stop_after_delay(2),
        retry=tenacity.retry_if_exception_type(ReturnCodeNotWritten),
        reraise=True,
    )
    async def _read_return_code(self, tmp_start) -> int:
        raw, _truncated = await self.agent_commands.read_file_capped_or_blank(
            vm_id=self.vm_id,
            filepath=f"{tmp_start}script.returncode",
            count=min(
                SandboxEnvironmentLimits.MAX_EXEC_OUTPUT_SIZE,
                _PVE_FILE_READ_MAX,
            ),
        )
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            raise ReturnCodeNotWritten()
        if self._RETURNCODE_RE.fullmatch(text) is None:
            # The guest owns this file, so this is a forged result rather than
            # tamper evidence; just fail with the VM named instead of a bare int().
            raise ValueError(
                f"VM {self.vm_id}: returncode file did not contain an exit code: "
                f"{text[:64]!r}"
            )
        return int(text)

    async def _read_exec_output(self, filepath: str) -> str:
        # decode=0 gives raw bytes; decode UTF-8 errors="replace" (output is
        # arbitrary bytes). Oversized output is flagged via `truncated`.
        limit = SandboxEnvironmentLimits.MAX_EXEC_OUTPUT_SIZE
        cap = min(limit, _PVE_FILE_READ_MAX)
        raw, truncated = await self.agent_commands.read_file_capped_or_blank(
            vm_id=self.vm_id,
            filepath=filepath,
            count=cap,
        )
        text = raw.decode("utf-8", errors="replace")
        if truncated:
            raise OutputLimitExceededError(
                SandboxEnvironmentLimits.MAX_EXEC_OUTPUT_SIZE_STR
                if limit <= _PVE_FILE_READ_MAX
                else _PVE_FILE_READ_MAX_STR,
                text,
            )
        return text

    # Platform-specific "file not found" messages from the QEMU guest agent.
    _FILE_NOT_FOUND_ERRORS = [
        "No such file or directory",  # Linux
        "cannot find the path",  # Windows
    ]

    async def _write_file_only(self, file: str, contents: str | bytes) -> None:
        if self.vm_id is None:
            raise ValueError("VM ID is not set")
        try:
            await self.agent_commands.write_file(
                vm_id=self.vm_id,
                content=contents
                if isinstance(contents, bytes)
                else contents.encode("UTF-8"),
                filepath=file,
            )
        except httpx.HTTPStatusError as ex:
            if "Agent error" in str(ex):
                ex_str = str(ex)
                matched = next(
                    (err for err in self._FILE_NOT_FOUND_ERRORS if err in ex_str), None
                )
                if matched:
                    raise FileNotFoundError(errno.ENOENT, matched, file)
                elif "Is a directory" in ex_str:
                    raise IsADirectoryError(errno.EISDIR, "Is a directory", file)
                else:
                    raise ex
            else:
                raise ex

    async def _upload_exec_script(
        self, script_path: str, script: str, is_windows: bool
    ) -> List[str]:
        """Upload the exec wrapper script; return the command that runs it.

        Tries write_file's ISO fast path first (>=128 KiB, Linux) and otherwise
        falls back to chunked QGA. Bootstrap-safe: reaches only _try_iso_write
        (→ IsoWriter, which never calls self.exec), _write_file_only, and
        _split_chunks — never self.exec / self.write_file, which re-enter exec
        and would recurse.
        """
        data = script.encode("utf-8")
        launch = ["cmd.exe", "/c", script_path] if is_windows else ["sh", script_path]

        # Reuse write_file's ISO fast path. On success the whole script is already
        # in the guest; just launch it. _try_iso_write is bootstrap-safe (no
        # self.exec), so this does not re-enter exec().
        if await self._try_iso_write(script_path, data):
            return launch

        if len(data) <= _WRITE_CHUNK_SIZE:
            await self._write_file_only(script_path, data)
            return launch

        chunks, width = _split_chunks(data)
        for i, chunk in enumerate(chunks):
            await self._write_file_only(f"{script_path}.part{i:0{width}d}", chunk)

        if is_windows:
            parts = "+".join(
                f'"{script_path}.part{i:0{width}d}"' for i in range(len(chunks))
            )
            return [
                "cmd.exe",
                "/c",
                f'copy /b {parts} "{script_path}" >nul && "{script_path}"',
            ]
        # Reassembly stays inline in the launched command rather than reusing
        # write_file's combine: that combine runs via self.exec (+ an
        # unconditional parent mkdir), which re-enters exec() -> here and recurses.
        # zero-padded names sort correctly under the glob, so cat reassembles in
        # order; the combine runs in the SAME launched command we already poll.
        return [
            "sh",
            "-c",
            f"cat {script_path}.part* > {script_path} && exec sh {script_path}",
        ]

    # Above this size, write_file uses the ISO fast path; below it, chunked
    # QGA. Not a true crossover: benchmarking (live ubuntu24.04) found ISO
    # wins down to ~8 KiB — it collapses to one in-guest exec, beating even
    # QGA's separate mkdir+write round-trips. Set deliberately above the
    # crossover so trivially-small writes stay on the simpler QGA path (no
    # storage upload, smaller failure surface) and keep that fallback path
    # exercised on the normal route. Linux only — Windows always chunks.
    ISO_WRITE_THRESHOLD_BYTES = 128 * 1024

    async def _try_iso_write(self, file: str, contents: str | bytes) -> bool:
        """Attempt ISO transfer; return False on ordinary failures or when skipped.

        Cancellation and malformed replies propagate and disable future ISO writes.
        """
        if (
            self._is_windows()
            or len(contents) < self.ISO_WRITE_THRESHOLD_BYTES
            or self._iso_fast_path_disabled
        ):
            return False
        # Hold the per-VM lock for the whole attach/copy/detach: it's a single
        # shared sata5 slot, so concurrent writes must serialise.
        async with self._iso_write_lock:
            # Re-check under the lock: a write we queued behind may have already
            # tripped the failure and disabled the fast path, in which case fall
            # straight through to chunked QGA.
            if self._iso_fast_path_disabled:
                return False
            try:
                content_bytes = (
                    contents
                    if isinstance(contents, bytes)
                    else contents.encode("utf-8")
                )
                iso_writer = IsoWriter(
                    async_proxmox=self.infra_commands.async_proxmox,
                    agent_commands=self.agent_commands,
                    storage_commands=self.qemu_commands.storage_commands,
                    node=self.infra_commands.node,
                )
                await iso_writer.write_file(self.vm_id, file, content_bytes)
                return True
            except (asyncio.CancelledError, GuestAgentTamperError):
                self._iso_fast_path_disabled = True
                raise
            except Exception as ex:
                # Persistent failure (iso_write already retried the first-call
                # "Can't open blockdev" race internally via detach + re-attach).
                # Usual causes: the VM template repurposed the sata5 slot; full
                # `local` storage so the ISO upload fails; or the guest kernel
                # refusing optical opens (dmesg shows AHCI / "Can't open
                # blockdev"). Disable for this VM's lifetime so we don't re-pay
                # ~3 s of ISO build+upload+attach on every subsequent large
                # write; fall through to chunked QGA.
                self._iso_fast_path_disabled = True
                self.logger.warning(
                    "iso_write fast path disabled for VM %s (writing %s); using "
                    "the chunked-QGA fallback for the rest of this VM's life. "
                    "Underlying error: %s",
                    self.vm_id,
                    file,
                    ex,
                )
                return False

    def _raise_for_as_user_failure(
        self, result: ExecResult[str], file: str, user: str
    ) -> None:
        if result.returncode == _NO_SUCH_USER_RC:
            raise SandboxUserUnsupportedError(
                f"User {user!r} does not exist on VM {self.vm_id}."
            )
        if result.returncode == _NO_SU_RC:
            raise SandboxUserUnsupportedError(
                f"Cannot read or write files as user {user!r} on VM {self.vm_id}: "
                "`su` is not installed."
            )
        stderr = result.stderr.casefold()
        if "permission denied" in stderr:
            raise PermissionError(errno.EACCES, "Permission denied", file)
        if "no such file or directory" in stderr:
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", file)
        if "is a directory" in stderr:
            raise IsADirectoryError(errno.EISDIR, "Is a directory", file)
        raise IOError(
            f"File operation on {file} as user {user!r} failed on VM {self.vm_id} "
            f"(returncode={result.returncode}): stderr={result.stderr!r}"
        )

    def _require_file_user_support(self, user: str) -> None:
        if self._is_windows():
            raise SandboxUserUnsupportedError(
                f"Cannot read or write files as user {user!r} on VM {self.vm_id}: "
                "not supported on Windows guests."
            )

    async def _write_file_as_user(
        self, file: str, contents: str | bytes, user: str
    ) -> None:
        self._require_file_user_support(user)
        parent = Path(file).parent.as_posix()
        # LC_ALL=C: _raise_for_as_user_failure matches on the error text.
        command = (
            f"export LC_ALL=C; mkdir -p -- {shlex.quote(parent)} "
            f"&& cat > {shlex.quote(file)}"
        )
        result = await self.exec(
            cmd=["sh", "-c", _WRITE_AS_USER_SCRIPT, "sh", user, command],
            input=contents,
        )
        if not result.success:
            self._raise_for_as_user_failure(result, file, user)

    async def _read_file_as_user(
        self, file: str, user: str, cap: int
    ) -> Tuple[bytes, bool]:
        """Read up to `cap` bytes of `file` as `user`; return (data, truncated)."""
        self._require_file_user_support(user)
        # One byte over the cap, so the staged copy is truncated on read exactly
        # when the file is over the cap.
        command = f"LC_ALL=C exec head -c {cap + 1} -- {shlex.quote(file)}"
        result = await self.exec(
            cmd=["sh", "-c", _READ_AS_USER_SCRIPT, "sh", user, command]
        )
        if not result.success:
            self._raise_for_as_user_failure(result, file, user)
        staged = result.stdout
        try:
            return await self.agent_commands.read_file_capped(
                vm_id=self.vm_id, filepath=staged, count=cap
            )
        finally:
            try:
                # No need to wait for the result of this.
                await self.agent_commands.exec_command(
                    vm_id=self.vm_id, command=["rm", "-f", "--", staged]
                )
            except GuestAgentTamperError:
                raise
            except Exception as ex:
                self.logger.warning(
                    "Temporary-file cleanup on VM %s failed: %s", self.vm_id, ex
                )

    @override
    async def write_file(
        self, file: str, contents: str | bytes, *, user: str | None = None
    ) -> None:
        # Writes contents to file, handling large files by splitting them into chunks
        # and recombining using cat (Linux) or copy /b (Windows).

        if user is not None:
            await self._write_file_as_user(file, contents, user)
            return

        is_windows = self._is_windows()

        # Linux large-file fast path: hot-plug ISO instead of chunked QGA. Skips
        # the parent-mkdir round-trip below — the in-guest ISO script does its own
        # `mkdir -p -- "$(dirname target)"`, so doing it here too would waste one
        # whole env.exec() (~2s of QGA round-trips).
        if await self._try_iso_write(file, contents):
            return

        content_bytes = (
            contents if isinstance(contents, bytes) else contents.encode("utf-8")
        )

        # Create parent directory
        if is_windows:
            parent_dir = str(PureWindowsPath(file).parent)
            await self.exec(
                cmd=[
                    "cmd.exe",
                    "/c",
                    f'if not exist "{parent_dir}" mkdir "{parent_dir}"',
                ]
            )
        else:
            await self.exec(
                cmd=["mkdir", "-p", "--", str(Path(file).parent.as_posix())]
            )

        # If content is small enough, write directly
        if len(content_bytes) <= _WRITE_CHUNK_SIZE:
            await self._write_file_only(file, content_bytes)
            return

        # For large contents, split into chunks
        chunks, padding_width = _split_chunks(content_bytes)

        # Use appropriate temp directory
        if is_windows:
            tmp_start = f"C:\\Windows\\Temp\\{__name__}_write_file_{time.time_ns()}_"
            temp_dir = f"{tmp_start}split_{PureWindowsPath(file).name}"
        else:
            tmp_start = f"/tmp/{__name__}_write_file_{time.time_ns()}_"
            temp_dir = f"{tmp_start}split_{Path(file).name}"

        try:
            if is_windows:
                await self.exec(
                    cmd=[
                        "cmd.exe",
                        "/c",
                        f'if not exist "{temp_dir}" mkdir "{temp_dir}"',
                    ]
                )
            else:
                await self.exec(cmd=["mkdir", "-p", "--", temp_dir])

            # Write chunks to temp files with zero-padded numbers
            for i, chunk in enumerate(chunks):
                if is_windows:
                    chunk_file = f"{temp_dir}\\chunk_{i:0{padding_width}d}"
                else:
                    chunk_file = f"{temp_dir}/chunk_{i:0{padding_width}d}"
                await self._write_file_only(chunk_file, chunk)

            if is_windows:
                # Batch script to combine chunks using copy /b
                combine_script = f'@echo off\r\ndel /f /q "{file}" 2>nul\r\n'
                for i in range(len(chunks)):
                    chunk_file = f"{temp_dir}\\chunk_{i:0{padding_width}d}"
                    if i == 0:
                        combine_script += f'copy /b "{chunk_file}" "{file}"\r\n'
                    else:
                        combine_script += (
                            f'copy /b "{file}"+"{chunk_file}" "{file}"\r\n'
                        )
                combine_script_path = f"{temp_dir}\\combine.bat"
                combine_cmd = ["cmd.exe", "/c", combine_script_path]
            else:
                # The destination and chunk dir are caller-chosen paths pasted
                # into a script sh runs in the guest, so they must be quoted or a
                # name like `a$(id).txt` runs as a command. The loop's exit code
                # is only the last cat's, so the byte count is what says every
                # chunk landed.
                seq_fmt = f"%0{padding_width}.0f"
                combine_script = (
                    f"target={shlex.quote(file)}\n"
                    f"chunks={shlex.quote(temp_dir)}\n"
                    f'rm -f -- "$target"\n'
                    f'for i in $(seq -f "{seq_fmt}" 0 {len(chunks) - 1}); do\n'
                    f'  cat "$chunks/chunk_$i" >> "$target"\n'
                    f"done\n"
                    f'[ "$(wc -c < "$target")" -eq {len(content_bytes)} ]\n'
                )
                combine_script_path = f"{temp_dir}/combine.sh"
                combine_cmd = ["sh", combine_script_path]

            await self._write_file_only(combine_script_path, combine_script)
            result = await self.exec(cmd=combine_cmd)
            if not result.success:
                raise IOError(
                    f"write_file: combining chunks into {file} failed "
                    f"(returncode={result.returncode}): stderr={result.stderr!r}"
                )

        finally:
            cleanup = (
                ["cmd.exe", "/c", f'rmdir /s /q "{temp_dir}"']
                if is_windows
                else ["rm", "-rf", temp_dir]
            )
            try:
                await within_budget(
                    self.exec(cmd=cleanup), CLEANUP_WAIT_SECONDS, independent=True
                )
            except GuestAgentTamperError:
                raise
            except Exception as ex:
                self.logger.warning(
                    "Temporary-file cleanup on VM %s failed: %s", self.vm_id, ex
                )

    @override
    async def read_file(  # type: ignore
        self, file: str, text: bool = True, *, user: str | None = None
    ) -> Union[str | bytes]:
        """Read a file from the sandbox environment.

        File size is limited to 16 MiB - this is a limitation of proxmox.
        This is a deviation from the Inspect spec which states 100 MiB.
        """
        if self.vm_id is None:
            raise ValueError("VM ID is not set")
        # PVE caps agent file-read at 16 MiB; cap at the (test-overridable)
        # Inspect limit, never above that.
        cap = min(SandboxEnvironmentLimits.MAX_READ_FILE_SIZE, _PVE_FILE_READ_MAX)
        try:
            if user is not None:
                data_bytes, truncated = await self._read_file_as_user(file, user, cap)
            else:
                data_bytes, truncated = await self.agent_commands.read_file_capped(
                    vm_id=self.vm_id,
                    filepath=file,
                    count=cap,
                )
        except httpx.HTTPStatusError as ex:
            if "Agent error" in str(ex):
                ex_str = str(ex)
                matched = next(
                    (err for err in self._FILE_NOT_FOUND_ERRORS if err in ex_str), None
                )
                if matched:
                    raise FileNotFoundError(errno.ENOENT, matched, file)
                elif "Is a directory" in ex_str:
                    raise IsADirectoryError(errno.EISDIR, "Is a directory", file)
                else:
                    raise ex
            else:
                raise ex
        if truncated:
            # File exceeds the cap; report the active limit (16 MiB or a test override).
            limit_str = (
                SandboxEnvironmentLimits.MAX_READ_FILE_SIZE_STR
                if SandboxEnvironmentLimits.MAX_READ_FILE_SIZE <= _PVE_FILE_READ_MAX
                else _PVE_FILE_READ_MAX_STR
            )
            raise OutputLimitExceededError(limit_str, None)
        if text:
            return data_bytes.decode("utf-8")
        else:
            return data_bytes

    @override
    async def connection(self, *, user: str | None = None) -> SandboxConnection:
        """
        Returns a connection to the sandbox.

        Raises:
           NotImplementedError: For sandboxes that don't provide connections
           ConnectionError: If sandbox is not currently running.
        """
        if self.vm_id is None:
            raise ConnectionError("Sandbox is not running")
        url = await self.qemu_commands.connection_url(self.vm_id)
        return SandboxConnection(type="proxmox", command=f"open '{url}'")

    async def create_snapshot(self, snapshot_name: str) -> None:
        """Creates a snapshot of the VM."""
        await self.agent_commands.create_snapshot(
            vm_id=self.vm_id, snapshot_name=snapshot_name
        )

    async def restore_snapshot(self, snapshot_name: str) -> None:
        """Restores a snapshot of the VM."""
        await self.agent_commands.rollback_to_snapshot(
            vm_id=self.vm_id, snapshot_name=snapshot_name
        )
        await self.qemu_commands.await_vm(
            vm_id=self.vm_id,
            requires_guest_agent=True,
            name=self.name,
        )
