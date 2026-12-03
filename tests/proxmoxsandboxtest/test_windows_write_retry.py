"""Windows writes of our own temp files: a held-open name, and the combine step."""

import base64
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from inspect_ai.util import ExecResult

from proxmoxsandbox._proxmox_sandbox_environment import (
    _WRITE_CHUNK_SIZE,
    ProxmoxSandboxEnvironment,
)
from proxmoxsandbox.schema import VmConfig, VmSourceConfig

TEMP = "C:\\Windows\\Temp\\"


def _agent_error(message: str) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://proxmox.test/agent/file-write")
    return httpx.HTTPStatusError(
        f"HTTP response error: 500 Agent error: {message}",
        request=request,
        response=httpx.Response(500, request=request),
    )


def _held_open(filepath: str) -> httpx.HTTPStatusError:
    return _agent_error(
        f"failed to open file '{filepath}': The process cannot access the file "
        "because it is being used by another process."
    )


class _Agent:
    """Records writes; refuses a name in `held_open` as Windows does."""

    def __init__(self, held_open=lambda filepath: False):
        self.held_open = held_open
        self.written: dict[str, bytes] = {}

    async def write_file(self, vm_id: int, content: bytes, filepath: str):
        if self.held_open(filepath):
            raise _held_open(filepath)
        self.written[filepath] = content


def _env(agent: _Agent) -> ProxmoxSandboxEnvironment:
    env = ProxmoxSandboxEnvironment(
        infra_commands=MagicMock(),
        agent_commands=agent,  # type: ignore[arg-type]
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
    env.exec = AsyncMock(  # type: ignore[method-assign]
        return_value=ExecResult(success=True, returncode=0, stdout="", stderr="")
    )
    return env


async def test_a_held_open_name_is_written_under_another_name():
    agent = _Agent(held_open=lambda filepath: filepath == f"{TEMP}chunk_3")
    assert await _env(agent)._write_temp_file(f"{TEMP}chunk_3", b"x") == (
        f"{TEMP}chunk_3.r1"
    )
    assert agent.written == {f"{TEMP}chunk_3.r1": b"x"}


async def test_a_renamed_script_still_ends_in_bat():
    agent = _Agent(held_open=lambda filepath: filepath.endswith("_script.bat"))
    launch = await _env(agent)._upload_exec_script(
        f"{TEMP}1_script.bat", "@echo off", is_windows=True
    )
    assert launch == ["cmd.exe", "/c", f"{TEMP}1_script.r1.bat"]


async def test_a_large_script_is_joined_from_the_parts_that_were_written():
    agent = _Agent(held_open=lambda filepath: filepath.endswith(".part1"))
    script = "x" * (2 * _WRITE_CHUNK_SIZE + 1)
    launch = await _env(agent)._upload_exec_script(
        f"{TEMP}1_script.bat", script, is_windows=True
    )
    assert (
        f'"{TEMP}1_script.bat.part0"+"{TEMP}1_script.bat.part1.r1"'
        f'+"{TEMP}1_script.bat.part2"'
    ) in launch[2]


async def test_names_run_out_after_four():
    agent = _Agent(held_open=lambda filepath: True)
    with pytest.raises(httpx.HTTPStatusError, match="being used by another process"):
        await _env(agent)._write_temp_file(f"{TEMP}chunk_3", b"x")
    assert agent.written == {}


async def test_another_agent_error_is_not_renamed_around():
    class _Refuses(_Agent):
        async def write_file(self, vm_id: int, content: bytes, filepath: str):
            raise _agent_error("failed to write to file: disk full")

    with pytest.raises(httpx.HTTPStatusError, match="disk full"):
        await _env(_Refuses())._write_temp_file(f"{TEMP}chunk_3", b"x")


async def test_the_combine_step_lists_the_chunks_that_were_written():
    agent = _Agent(held_open=lambda filepath: filepath.endswith("chunk_1"))
    env = _env(agent)
    await env.write_file(f"{TEMP}big.bin", b"x" * (2 * _WRITE_CHUNK_SIZE + 1))

    (list_path,) = (path for path in agent.written if path.endswith("chunks.txt"))
    assert agent.written[list_path] == b"chunk_0\r\nchunk_1.r1\r\nchunk_2\r\n"
    (script_path,) = (path for path in agent.written if path.endswith("combine.bat"))
    script = agent.written[script_path].decode()
    assert f'in ("{list_path}")' in script
    assert f"=={2 * _WRITE_CHUNK_SIZE + 1} " in script


async def test_the_combine_script_fits_in_one_write_for_a_100_mib_file():
    agent = _Agent()
    await _env(agent).write_file(f"{TEMP}big.bin", bytes(100 * 1024 * 1024))
    for name in ("combine.bat", "chunks.txt"):
        (path,) = (path for path in agent.written if path.endswith(name))
        # PVE's limit on the base64 `content` of one agent file-write
        assert len(base64.b64encode(agent.written[path])) <= 61440
