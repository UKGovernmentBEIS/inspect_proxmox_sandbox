"""read_file() and write_file() with a `user`, without a Proxmox instance."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from inspect_ai.util import ExecResult, SandboxUserUnsupportedError

from proxmoxsandbox._proxmox_sandbox_environment import ProxmoxSandboxEnvironment
from proxmoxsandbox.schema import OsType, VmConfig, VmSourceConfig


def _make_sandbox(
    exec_result: ExecResult[str] | None = None, os_type: OsType = "l26"
) -> tuple[ProxmoxSandboxEnvironment, AsyncMock, MagicMock]:
    """Returns the sandbox, its mocked exec() and its mocked agent commands."""
    agent_commands = MagicMock()
    agent_commands.exec_command = AsyncMock()
    exec_mock = AsyncMock(return_value=exec_result)
    env = ProxmoxSandboxEnvironment(
        infra_commands=MagicMock(),
        agent_commands=agent_commands,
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
    return env, exec_mock, agent_commands


def _failed(returncode: int, stderr: str = "") -> ExecResult[str]:
    return ExecResult(success=False, returncode=returncode, stdout="", stderr=stderr)


async def test_read_file_as_user_reads_the_copy_made_as_that_user() -> None:
    env, exec_mock, agent_commands = _make_sandbox(
        ExecResult(success=True, returncode=0, stdout="/tmp/tmp.staged", stderr="")
    )
    agent_commands.read_file_capped = AsyncMock(return_value=(b"data", False))

    assert await env.read_file("/home/alice/it's.txt", user="alice") == "data"

    cmd = exec_mock.call_args.kwargs["cmd"]
    assert cmd[-2] == "alice"
    assert cmd[-1].endswith("""-- '/home/alice/it'"'"'s.txt'""")
    assert exec_mock.call_args.kwargs.get("user") is None
    assert (
        agent_commands.read_file_capped.call_args.kwargs["filepath"]
        == "/tmp/tmp.staged"
    )
    agent_commands.exec_command.assert_awaited_once_with(
        vm_id=100, command=["rm", "-f", "--", "/tmp/tmp.staged"]
    )


async def test_write_file_as_user_pipes_contents_to_a_command_run_as_that_user() -> (
    None
):
    env, exec_mock, agent_commands = _make_sandbox(
        ExecResult(success=True, returncode=0, stdout="", stderr="")
    )

    await env.write_file("/home/alice/dir/f", b"\x00\xff", user="alice")

    kwargs = exec_mock.call_args.kwargs
    assert kwargs["input"] == b"\x00\xff"
    assert kwargs["cmd"][-2] == "alice"
    assert kwargs["cmd"][-1].endswith(
        "mkdir -p -- /home/alice/dir && cat > /home/alice/dir/f"
    )
    assert kwargs.get("user") is None


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (_failed(96), SandboxUserUnsupportedError),
        (_failed(95), SandboxUserUnsupportedError),
        (
            _failed(1, "head: cannot open '/f' for reading: Permission denied"),
            PermissionError,
        ),
        (_failed(2, "sh: 1: cannot create /f: Permission denied"), PermissionError),
        (
            _failed(1, "head: cannot open '/f' for reading: No such file or directory"),
            FileNotFoundError,
        ),
        (_failed(1, "head: error reading '/f': Is a directory"), IsADirectoryError),
        (_failed(1, "su: Authentication failure"), IOError),
    ],
)
async def test_failure_as_user_maps_to_the_documented_exception(
    result: ExecResult[str], expected: type[Exception]
) -> None:
    env, exec_mock, agent_commands = _make_sandbox(result)
    with pytest.raises(expected) as read_error:
        await env.read_file("/f", user="alice")
    with pytest.raises(expected) as write_error:
        await env.write_file("/f", "contents", user="alice")
    # Subclass checks would pass an IOError expectation for any OSError.
    assert type(read_error.value) is type(write_error.value) is expected


async def test_windows_guest_rejects_a_file_user() -> None:
    env, exec_mock, agent_commands = _make_sandbox(os_type="win11")
    with pytest.raises(SandboxUserUnsupportedError):
        await env.read_file("C:\\f", user="alice")
    with pytest.raises(SandboxUserUnsupportedError):
        await env.write_file("C:\\f", "contents", user="alice")
    exec_mock.assert_not_awaited()
