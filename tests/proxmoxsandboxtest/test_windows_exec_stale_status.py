"""Windows exec does not take an earlier process's exit status for its own."""

from unittest.mock import AsyncMock, MagicMock

import pytest
import tenacity

from proxmoxsandbox._impl.qga_responses import ExecStatus
from proxmoxsandbox._proxmox_sandbox_environment import ProxmoxSandboxEnvironment
from proxmoxsandbox.schema import OsType, VmConfig, VmSourceConfig

WRAPPER_PID = 7
CLEANUP_PID = 8


class _Agent:
    """A guest agent that keeps each finished process's status until it is read.

    `records[pid]` is what the agent holds for that pid, oldest first. The
    command's result files appear when the last record for the wrapper's pid has
    been reported as exited, which is when the command itself has finished, or
    from the start with `already_finished`.
    """

    def __init__(
        self,
        wrapper_records: list[ExecStatus],
        writes_exit_code=True,
        already_finished=False,
    ):
        self.already_finished = already_finished
        self.records = {
            WRAPPER_PID: wrapper_records,
            CLEANUP_PID: [ExecStatus(exited=1, exitcode=0)],
        }
        self.writes_exit_code = writes_exit_code
        self.pids = iter([WRAPPER_PID, CLEANUP_PID])
        self.reads: list[str] = []
        self.write_file = AsyncMock()

    async def exec_command(self, vm_id: int, command: list[str]) -> int:
        return next(self.pids)

    async def exec_status_if_known(self, vm_id: int, pid: int) -> ExecStatus | None:
        held = self.records[pid]
        if not held:
            return None
        status = held[0]
        if status.exited == 1:
            held.pop(0)
        else:
            held[0] = status.model_copy(update={"exited": 1})
        return status

    async def get_agent_exec_status(self, vm_id: int, pid: int) -> ExecStatus:
        return await self.exec_status_if_known(vm_id, pid) or ExecStatus(exited=1)

    async def read_file_capped_or_blank(self, vm_id: int, filepath: str, count: int):
        stream = filepath.rsplit(".", 1)[-1]
        self.reads.append(stream)
        if self.records[WRAPPER_PID] and not self.already_finished:
            return (b"", False)  # the command still has its files open
        if stream == "returncode":
            return (b"3" if self.writes_exit_code else b"", False)
        return (b"hi\n" if stream == "stdout" else b"", False)


def _env(agent: _Agent, os_type: OsType = "win10") -> ProxmoxSandboxEnvironment:
    return ProxmoxSandboxEnvironment(
        infra_commands=MagicMock(),
        agent_commands=agent,  # type: ignore[arg-type]
        ipam_mappings=(),
        vm_id=100,
        name="vm",
        all_vms={
            100: VmConfig(
                vm_source_config=VmSourceConfig(existing_vm_template_tag="t"),
                name="vm",
                os_type=os_type,
            )
        },
        sdn_zone_id=None,
        instance=None,
        pool_id=None,
        os_type=os_type,
    )


@pytest.fixture(autouse=True)
def exit_code_read_once(monkeypatch):
    # The exit-code read otherwise waits 2 s for a file that is not there
    monkeypatch.setattr(
        ProxmoxSandboxEnvironment._read_return_code.retry,  # type: ignore[attr-defined]
        "stop",
        tenacity.stop_after_attempt(1),
    )


STALE = ExecStatus(exited=1, exitcode=5)
OURS_EXITED = ExecStatus(exited=1, exitcode=0)
OURS_RUNNING = ExecStatus(exited=0)


@pytest.mark.parametrize("ours", [OURS_EXITED, OURS_RUNNING])
async def test_an_earlier_process_status_for_the_same_pid_is_discarded(ours):
    agent = _Agent([STALE, ours])
    result = await _env(agent).exec(["cmd", "/c", "echo hi"], timeout=5)
    assert (result.stdout, result.returncode) == ("hi\n", 3)


async def test_several_earlier_statuses_for_the_same_pid_are_discarded():
    agent = _Agent([STALE, STALE, STALE, OURS_EXITED])
    result = await _env(agent).exec(["cmd", "/c", "echo hi"], timeout=5)
    assert (result.stdout, result.returncode) == ("hi\n", 3)


async def test_an_earlier_status_with_stderr_is_discarded_when_the_command_is_done():
    earlier = ExecStatus.model_validate({"exited": 1, "err-data": "not ours"})
    agent = _Agent([earlier, OURS_EXITED], already_finished=True)
    result = await _env(agent).exec(["cmd", "/c", "echo hi"], timeout=5)
    assert (result.stdout, result.stderr, result.returncode) == ("hi\n", "", 3)


async def test_output_is_read_after_the_exit_code():
    agent = _Agent([OURS_EXITED])
    await _env(agent).exec(["cmd", "/c", "echo hi"], timeout=5)
    assert agent.reads == ["returncode", "stdout", "stderr"]


async def test_a_wrapper_that_wrote_no_exit_code_is_reported_as_killed():
    agent = _Agent([OURS_EXITED], writes_exit_code=False)
    result = await _env(agent).exec(["cmd", "/c", "echo hi"], timeout=5)
    assert result.returncode == 137
    assert "terminated before writing an exit code" in result.stderr


async def test_the_cleanup_status_is_read_so_the_agent_forgets_its_pid():
    agent = _Agent([OURS_EXITED])
    await _env(agent).exec(["cmd", "/c", "echo hi"], timeout=5)
    assert agent.records[CLEANUP_PID] == []


async def test_linux_reads_the_exit_code_last_and_leaves_the_cleanup_unread():
    agent = _Agent([OURS_EXITED])
    result = await _env(agent, os_type="l26").exec(["echo", "hi"], timeout=5)
    assert (result.stdout, result.returncode) == ("hi\n", 3)
    assert agent.reads == ["stdout", "stderr", "returncode"]
    assert len(agent.records[CLEANUP_PID]) == 1


async def test_an_agent_that_always_reports_exited_does_not_keep_exec_asking():
    class _AlwaysExited(_Agent):
        asked = 0

        async def exec_status_if_known(self, vm_id: int, pid: int) -> ExecStatus:
            self.asked += 1
            return STALE

    agent = _AlwaysExited([STALE], writes_exit_code=False)
    result = await _env(agent).exec(["cmd", "/c", "echo hi"], timeout=5)
    assert result.returncode == 137
    assert agent.asked <= 20
