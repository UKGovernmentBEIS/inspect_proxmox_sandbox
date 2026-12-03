import asyncio
import base64
import time
from logging import getLogger
from typing import List, Tuple

import httpx
from inspect_ai.util import SandboxUnavailableError, trace_action

from proxmoxsandbox._impl.async_proxmox import (
    AsyncProxmoxAPI,
    ProxmoxJsonDataType,
    ProxmoxTaskError,
)
from proxmoxsandbox._impl.deadline import within_budget
from proxmoxsandbox._impl.qga_responses import (
    ExecReturn,
    ExecStatus,
    parse_guest,
)

# Transient failures talking to the QEMU guest agent (QGA), all retried:
#   * httpx transport errors - the Proxmox API host was briefly unreachable,
#     timed out, or dropped the connection mid-request (ConnectError,
#     ConnectTimeout, ReadTimeout, ReadError, RemoteProtocolError, ...).
#   * 5xx responses from QGA endpoints - 500 (the virtio-serial channel
#     between QEMU and the guest agent drops intermittently, ~5-7% of calls
#     on Windows, surfacing as "got timeout", "is not running", "being used
#     by another process", etc.) and Proxmox's non-standard 596/597
#     "Broken pipe" returned when streaming large file-reads back.
#
# Every QGA call is retried on these - including exec-start: a retry can only
# double-launch the command if the agent received it but the pid response was
# lost (a narrow window, since exec-start returns immediately), and the wrapper
# script's flock guard makes a double launch run the command once anyway. The
# exec-status read is single-shot (the agent discards a finished process's
# output once read), so get_agent_exec_status falls back to the on-disk results
# if a retry finds the PID gone.
# Exception: a 500 for a missing file, an unreadable file (e.g. "Is a
# directory"), or a gone PID is surfaced immediately (it will not change on
# retry); callers turn those into empty content / a disk fallback / an error.
_QGA_MAX_RETRIES = 25
_QGA_RETRY_BASE_DELAY = 2.0  # seconds; doubled each attempt, capped below
_QGA_RETRY_MAX_DELAY = 20.0  # seconds
# Limit requests and retry sleeps together, including a request that never returns.
_QGA_RETRY_MAX_TOTAL_SECONDS = 600.0

# qm cleanup waits up to 60 s for the config lock, then holds it for up to 30 s
_ROLLBACK_LOCK_TIMEOUT = 120.0


def _is_pid_gone(exc: httpx.HTTPStatusError) -> bool:
    """Whether a QGA error says the PID is unknown.

    QGA only forgets a PID once the process has finished AND its exec-status
    was read (the agent discards a finished process's output after one read),
    so this reliably means "it completed". The agent renders the message as
    e.g. "Agent error: PID ld does not exist" (the id is a stray %ld), so we
    match on the stable "does not exist" rather than the pid.
    """
    return "does not exist" in str(exc).casefold()


def is_transient_qga_error(exc: Exception) -> bool:
    """Whether an error talking to the QGA is worth retrying."""
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        status_code = exc.response.status_code
        if status_code == 500 and (
            "no such file" in str(exc).casefold()
            or "failed to open file" in str(exc).casefold()
            # Guest-side read errno (e.g. "Is a directory", "Permission
            # denied"): won't change on retry. Transient large-read
            # failures come back as 596/597, not 500.
            or "failed to read file" in str(exc).casefold()
            # exec-status for a finished+already-read PID; not transient.
            # get_agent_exec_status converts this into a disk fallback.
            or _is_pid_gone(exc)
        ):
            return False
        return status_code >= 500
    return False


class GuestExecNotStartedError(SandboxUnavailableError):
    """exec() could not reach the guest agent before launching the command."""

    def __init__(self) -> None:
        # Inspect shows this text to the model, so it says nothing about the host
        super().__init__(
            "The sandbox is not running or cannot be reached, "
            "so the command was not launched."
        )


class AgentCommands:
    logger = getLogger(__name__)

    TRACE_NAME = "proxmox_agent_command"

    async_proxmox: AsyncProxmoxAPI
    node: str

    def __init__(
        self,
        async_proxmox: AsyncProxmoxAPI,
        node: str,
        *,
        qga_max_retries: int = _QGA_MAX_RETRIES,
    ):
        self.async_proxmox = async_proxmox
        self.node = node
        self._qga_max_retries = qga_max_retries

    async def _retry_on_qga_error(self, label: str, coro_fn):
        """Retry a coroutine function on transient QGA / transport errors."""
        max_retries = self._qga_max_retries

        async def retry():
            for attempt in range(1, max_retries + 1):
                try:
                    return await coro_fn()
                except (httpx.HTTPStatusError, httpx.TransportError) as e:
                    if attempt == max_retries or not is_transient_qga_error(e):
                        raise
                    delay = min(
                        _QGA_RETRY_BASE_DELAY * 2 ** (attempt - 1),
                        _QGA_RETRY_MAX_DELAY,
                    )
                    self.logger.warning(
                        "%s failed (attempt %s/%s), retrying in %.1fs: %s",
                        label,
                        attempt,
                        max_retries,
                        delay,
                        e,
                    )
                    await asyncio.sleep(delay)

        try:
            return await within_budget(retry(), _QGA_RETRY_MAX_TOTAL_SECONDS)
        except TimeoutError as exc:
            raise TimeoutError(
                f"{label} exceeded its guest-agent waiting allowance"
            ) from exc

    async def get_agent_exec_status(self, vm_id: int, pid: int) -> ExecStatus:
        # The status read is single-shot (the agent discards a finished
        # process's output after one successful read), so a retry whose first
        # attempt's response was lost could find the PID already gone. That is
        # safe here: the wrapper script writes stdout/stderr/returncode to disk
        # before exit, so a gone PID just means "finished" - report exited and
        # let exec() read the results from disk. This makes the call idempotent
        # and freely retryable.
        if type(pid) is not int or pid <= 0:
            # Belt and braces: exec_command only hands out validated pids.
            raise ValueError(f"refusing to query exec-status for pid {pid!r}")
        path = f"/nodes/{self.node}/qemu/{vm_id}/agent/exec-status?pid={pid}"
        try:
            raw = await self._retry_on_qga_error(
                f"exec-status vm={vm_id} pid={pid}",
                lambda: self.async_proxmox.request("GET", path),
            )
        except httpx.HTTPStatusError as e:
            if _is_pid_gone(e):
                self.logger.warning(
                    f"exec-status vm={vm_id} pid={pid}: PID gone, assuming the "
                    f"process finished and reading its results from disk"
                )
                return ExecStatus(exited=1)
            raise
        return parse_guest(ExecStatus, vm_id, "exec-status", raw)

    async def write_file(self, vm_id: int, content: bytes, filepath: str):
        """Write a file to the VM using QEMU agent."""
        path = f"/nodes/{self.node}/qemu/{vm_id}/agent/file-write"
        data: ProxmoxJsonDataType = {
            # It's necessary to encode the content as base-64 ourselves,
            # otherwise a string with non-ASCII characters gets mangled
            # You see the following:
            # ERROR: ResourceException('500 Internal Server Error: Wide character in subroutine entry at /usr/share/perl5/PVE/API2/Qemu/Agent.pm line 491.')  # noqa: E501
            "content": base64.b64encode(content).decode(),
            "file": filepath,
            # encode=0 instead of encode=False is surprising as it's a binary,
            # but encode=False doesn't work, nor does encode="false"
            "encode": 0,
        }
        with trace_action(
            self.logger,
            self.TRACE_NAME,
            f"write_file {vm_id=} {filepath=} {len(content)=}",
        ):
            return await self._retry_on_qga_error(
                f"write_file vm={vm_id} {filepath}",
                lambda: self.async_proxmox.request("POST", path, json=data),
            )

    async def exec_command(self, vm_id: int, command: List[str]) -> int:
        """Execute a command in the VM using QEMU agent; returns its pid.

        Every element of `command` MUST be ASCII. A single non-ASCII byte in
        the QMP guest-exec arguments breaks Proxmox's agent bridge: the call
        times out and the next one reports "QEMU guest agent is not running"
        (upstream bug report: https://bugzilla.proxmox.com/show_bug.cgi?id=6609 ).
        """
        with trace_action(
            self.logger, self.TRACE_NAME, f"exec_command {vm_id=} {command=}"
        ):
            # Retried like everything else. A retry only double-launches if the
            # agent received the request but the pid response was lost; the
            # wrapper script's flock guard makes that run the command once.
            path = f"/nodes/{self.node}/qemu/{vm_id}/agent/exec"
            data: ProxmoxJsonDataType = {"command": command}
            raw = await self._retry_on_qga_error(
                f"exec_command vm={vm_id}",
                lambda: self.async_proxmox.request("POST", path, json=data),
            )
            return parse_guest(ExecReturn, vm_id, "exec", raw).pid

    async def read_file_capped(
        self, vm_id: int, filepath: str, count: int, ping_first: bool = False
    ) -> Tuple[bytes, bool]:
        """Retried decode=0 read of up to `count` bytes; returns (data, truncated).

        `ping_first` sends an agent ping ahead of each attempt.
        """

        async def read() -> Tuple[bytes, bool]:
            if ping_first:
                await self.async_proxmox.request(
                    "POST", f"/nodes/{self.node}/qemu/{vm_id}/agent/ping"
                )
            return await self.async_proxmox.read_file_capped(
                self.node, vm_id, filepath, count
            )

        with trace_action(
            self.logger,
            self.TRACE_NAME,
            f"read_file_capped {vm_id=} {filepath=} {count=}",
        ):
            return await self._retry_on_qga_error(
                f"read_file_capped vm={vm_id} {filepath}", read
            )

    async def read_file_capped_or_blank(
        self, vm_id: int, filepath: str, count: int, ping_first: bool = False
    ) -> Tuple[bytes, bool]:
        """Like read_file_capped but returns (b"", False) for a missing file."""
        try:
            return await self.read_file_capped(vm_id, filepath, count, ping_first)
        except httpx.HTTPStatusError as e:
            msg = str(e).casefold()
            if e.response.status_code == 500 and (
                "no such file" in msg or "failed to open file" in msg
            ):
                return b"", False
            raise

    async def create_snapshot(self, vm_id: int, snapshot_name: str) -> None:
        path = f"/nodes/{self.node}/qemu/{vm_id}/snapshot"
        data: ProxmoxJsonDataType = {"snapname": snapshot_name, "vmstate": 1}
        upid = await self.async_proxmox.request("POST", path, json=data)
        await self.async_proxmox.wait_for_task(upid=upid)

    async def rollback_to_snapshot(self, vm_id: int, snapshot_name: str) -> None:
        path = f"/nodes/{self.node}/qemu/{vm_id}/snapshot/{snapshot_name}/rollback"
        upid = await self.async_proxmox.request("POST", path)
        await self.async_proxmox.wait_for_task(upid=upid)
        await self._await_config_lock_after_rollback(vm_id)

    async def _await_config_lock_after_rollback(self, vm_id: int) -> None:
        """Wait until the VM's config lock can be taken again after a rollback.

        After a rollback, Proxmox's `qm cleanup` for the old QEMU holds the lock
        for 30 s (cleanup in qemu-server's PVE/CLI/qm.pm), and any snapshot,
        rollback or stop of the VM fails with "can't lock file ... got timeout".
        Resuming a running VM takes the same lock and does nothing else.
        """
        deadline = time.monotonic() + _ROLLBACK_LOCK_TIMEOUT
        while True:
            upid = await self.async_proxmox.request(
                "POST", f"/nodes/{self.node}/qemu/{vm_id}/status/resume"
            )
            try:
                await self.async_proxmox.wait_for_task(upid=upid)
                return
            except ProxmoxTaskError as e:
                if "can't lock file" not in e.exitstatus:
                    raise
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        f"VM {vm_id}: config lock still held "
                        f"{_ROLLBACK_LOCK_TIMEOUT:g}s after a snapshot rollback"
                    ) from e
