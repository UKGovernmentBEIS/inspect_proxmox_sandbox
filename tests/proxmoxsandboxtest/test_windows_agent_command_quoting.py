"""Commands exec sends straight to the Windows agent carry no double quote.

The Windows agent backslash-escapes a double quote inside an argument, and
cmd.exe then fails the command.
"""

from unittest.mock import AsyncMock, MagicMock

from proxmoxsandbox import _proxmox_sandbox_environment as mod
from proxmoxsandbox._impl.qga_responses import ExecStatus
from proxmoxsandbox._proxmox_sandbox_environment import ProxmoxSandboxEnvironment
from proxmoxsandbox.schema import VmConfig, VmSourceConfig


def _env() -> tuple[ProxmoxSandboxEnvironment, MagicMock]:
    agent = MagicMock()
    agent.write_file = AsyncMock()
    agent.exec_command = AsyncMock(return_value=7)
    agent.get_agent_exec_status = AsyncMock(return_value=ExecStatus(exited=1))
    agent.read_file_capped_or_blank = AsyncMock(return_value=(b"0", False))
    env = ProxmoxSandboxEnvironment(
        infra_commands=MagicMock(),
        agent_commands=agent,
        ipam_mappings=(),
        vm_id=100,
        name="vm",
        all_vms={
            100: VmConfig(
                vm_source_config=VmSourceConfig(existing_vm_template_tag="t"),
                name="vm",
                os_type="win10",
            )
        },
        sdn_zone_id=None,
        instance=None,
        pool_id=None,
        os_type="win10",
    )
    return env, agent


def _agent_commands(agent: MagicMock) -> list[list[str]]:
    return [call.kwargs["command"] for call in agent.exec_command.await_args_list]


async def test_launch_and_cleanup_of_a_small_command():
    env, agent = _env()
    await env.exec(["cmd", "/c", "echo hi"], timeout=5)
    launch, cleanup = _agent_commands(agent)
    assert cleanup[:2] == ["cmd.exe", "/c"]
    assert cleanup[2].startswith("del /f /q C:\\Windows\\Temp\\")
    assert cleanup[2].endswith("_* 2>nul")
    assert not any('"' in argument for argument in launch + cleanup)


async def test_launch_of_a_command_whose_script_is_sent_in_parts():
    env, agent = _env()
    await env.exec(["cmd", "/c", "echo", "x" * (mod._WRITE_CHUNK_SIZE + 1)], timeout=5)
    launch, _cleanup = _agent_commands(agent)
    assert launch[2].startswith("copy /b C:\\Windows\\Temp\\")
    assert ".part0+C:\\Windows\\Temp\\" in launch[2]
    assert '"' not in launch[2]
