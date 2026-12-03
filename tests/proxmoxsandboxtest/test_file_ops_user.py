"""read_file() and write_file() with a `user`: cases the live self-check can't reach."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from inspect_ai.util import ExecResult, SandboxUserUnsupportedError

from proxmoxsandbox._proxmox_sandbox_environment import ProxmoxSandboxEnvironment
from proxmoxsandbox.schema import OsType, VmConfig, VmSourceConfig


def _make_sandbox(
    exec_result: ExecResult[str] | None = None, os_type: OsType = "l26"
) -> tuple[ProxmoxSandboxEnvironment, AsyncMock]:
    """Returns the sandbox and its mocked exec()."""
    exec_mock = AsyncMock(return_value=exec_result)
    env = ProxmoxSandboxEnvironment(
        infra_commands=MagicMock(),
        agent_commands=MagicMock(),
        ipam_mappings=(),
        vm_id=100,
        name="test-sandbox",
        all_vms={
            100: VmConfig(
                vm_source_config=VmSourceConfig(built_in="ubuntu24.04"),
                name="test-sandbox",
            )
        },
        sdn_zone_id=None,
        instance=None,
        pool_id=None,
        os_type=os_type,
    )
    env.exec = exec_mock  # type: ignore[method-assign]
    return env, exec_mock


async def test_guest_without_su_rejects_a_file_user() -> None:
    env, _ = _make_sandbox(
        ExecResult(success=False, returncode=95, stdout="", stderr="")
    )
    with pytest.raises(SandboxUserUnsupportedError, match="`su` is not installed"):
        await env.read_file("/f", user="alice")
    with pytest.raises(SandboxUserUnsupportedError, match="`su` is not installed"):
        await env.write_file("/f", "contents", user="alice")


async def test_windows_guest_rejects_a_file_user() -> None:
    env, exec_mock = _make_sandbox(os_type="win11")
    with pytest.raises(SandboxUserUnsupportedError):
        await env.read_file("C:\\f", user="alice")
    with pytest.raises(SandboxUserUnsupportedError):
        await env.write_file("C:\\f", "contents", user="alice")
    exec_mock.assert_not_awaited()
