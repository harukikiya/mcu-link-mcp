"""server.py のテストです。MCP のやり取りを通して、ツールを呼んで確かめます。

``Client`` にサーバーのオブジェクトをそのまま渡すと、別のプロセスを起動せずに、メモリの中で MCP の接続ができます。
Claude Code と同じ流れ（ツールの一覧を取る → ツールを呼ぶ）を、シミュレートしたチップで動かします。
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from mcp.client import Client
from mcp.server.mcpserver import MCPServer

from mcu_link_mcp.firmware import Firmware
from mcu_link_mcp.server import build_server, parse_settings
from mcu_link_mcp.settings import Settings

from .conftest import FIXTURES, PACK, Board, line_of
from .sim.chip import SimChip
from .sim.probe import SimProbe

# このファイルのテストは、すべて非同期（async）で動かします。
pytestmark = pytest.mark.anyio

READ_ONLY = {
    "status", "list_probes", "wait_for_halt", "read_variable", "read_memory", "read_registers", "backtrace",
    "diagnose_fault", "find_symbol", "list_peripherals", "read_log",
}
CONTROL = {
    "connect", "disconnect", "halt", "resume", "step", "reset", "set_breakpoint", "set_watchpoint",
    "remove_breakpoint", "read_peripheral",
}
WRITING = {"write_memory", "flash"}

MakeServer = Callable[..., MCPServer]


@pytest.fixture
def make_server(elf: Path, probe: SimProbe) -> Iterator[MakeServer]:
    """設定を変えたサーバーを作る関数です。シリアルポートは、ないことにします。"""
    releases: list[Callable[[], None]] = []

    def make(**settings: Any) -> MCPServer:
        options: dict[str, Any] = {"pack": PACK, "elf": elf, "serial_port": "/dev/none", **settings}
        server, release = build_server(Settings(**options), lambda: [probe])
        releases.append(release)
        return server

    yield make
    for release in releases:
        release()


async def call(client: Client, tool: str, /, **arguments: Any) -> dict[str, Any]:
    """ツールを呼び、うまくいったことを確かめて、結果を返します。"""
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content[0].text
    assert result.structured_content is not None
    return result.structured_content


async def fail(client: Client, tool: str, /, **arguments: Any) -> str:
    """ツールを呼び、失敗したことを確かめて、AI に届く文を返します。"""
    result = await client.call_tool(tool, arguments)
    assert result.is_error
    return result.content[0].text


# -----------------------------------------------------------------------------
# ツールの一覧
# -----------------------------------------------------------------------------

async def test_writing_tools_need_permission(make_server: MakeServer) -> None:
    """チップを書き換えるツールは、--allow-write を付けたときだけ、一覧に出ます。"""
    async with Client(make_server()) as client:
        tools = (await client.list_tools()).tools
        assert {tool.name for tool in tools} == READ_ONLY | CONTROL
        assert "--allow-write" in (await call(client, "status"))["writing"]
    async with Client(make_server(allow_write=True)) as client:
        tools = (await client.list_tools()).tools
        assert {tool.name for tool in tools} == READ_ONLY | CONTROL | WRITING
        assert "writing" not in await call(client, "status")


async def test_annotations_tell_the_effect(make_server: MakeServer) -> None:
    """AI のアプリが、確認なしで呼んでよいかを判断できるように、影響の大きさを注釈で伝えます。"""
    async with Client(make_server(allow_write=True)) as client:
        tools = (await client.list_tools()).tools
    assert {tool.name for tool in tools if tool.annotations and tool.annotations.read_only_hint} == READ_ONLY
    assert {tool.name for tool in tools if tool.annotations and tool.annotations.destructive_hint} == WRITING


async def test_every_parameter_is_described(make_server: MakeServer) -> None:
    async with Client(make_server(allow_write=True)) as client:
        tools = (await client.list_tools()).tools
    for tool in tools:
        assert tool.description
        for name, schema in tool.input_schema.get("properties", {}).items():
            assert schema.get("description"), f"{tool.name} の {name} に説明がありません"


# -----------------------------------------------------------------------------
# ひととおりの使い方
# -----------------------------------------------------------------------------

async def test_debugging_a_running_program(make_server: MakeServer, chip: SimChip) -> None:
    """様子を見る → 止める場所を決める → 待つ → 呼び出しと変数を見る → 手放す、の流れです。"""
    async with Client(make_server()) as client:
        assert (await call(client, "status"))["connected"] is False
        line = line_of("DEMO_SCALE_RETURN")
        placed = await call(client, "set_breakpoint", location=f"demo.c:{line}")
        stopped = await call(client, "wait_for_halt", seconds=20)
        assert stopped["hit"] == [placed["number"]]
        assert stopped["source"] == f"demo.c:{line}"

        frames = (await call(client, "backtrace", include_locals=True))["frames"]
        assert frames[0]["locals"]["scaled"] == -400
        assert (await call(client, "step"))["state"] == "halted"
        assert (await call(client, "read_registers"))["pc"]
        assert (await call(client, "status"))["breakpoints"][0]["number"] == placed["number"]

        assert await call(client, "remove_breakpoint") == {"removed": [placed["number"]]}
        assert await call(client, "resume") == {"state": "running"}
        assert await call(client, "disconnect") == {"connected": False}
        assert not chip.halted


async def test_resume_can_wait(make_server: MakeServer) -> None:
    async with Client(make_server()) as client:
        await call(client, "connect", mode="halt")
        await call(client, "set_breakpoint", location="demo_step")
        assert (await call(client, "resume", wait_seconds=20))["reason"] == "breakpoint"
        await call(client, "remove_breakpoint")
        assert (await call(client, "resume", wait_seconds=0.1))["state"] == "running"


async def test_finding_the_cause_of_a_fault(make_server: MakeServer) -> None:
    async with Client(make_server(allow_write=True)) as client:
        await call(client, "set_breakpoint", location="demo_step")
        await call(client, "wait_for_halt", seconds=20)
        await call(client, "write_memory", location="g_fault_request", values=[1])
        await call(client, "remove_breakpoint")
        await call(client, "set_breakpoint", location="HardFault_Handler")
        assert (await call(client, "resume", wait_seconds=20))["exception"] == "HardFault"
        result = await call(client, "diagnose_fault")
    assert result["origin"]["source"] == f"demo.c:{line_of('DEMO_BAD_READ')}"


async def test_reset_and_flash(make_server: MakeServer) -> None:
    async with Client(make_server(allow_write=True)) as client:
        assert (await call(client, "reset", halt=True))["function"] == "Reset_Handler"
        result = await call(client, "flash")
        assert result["verified"] is True
        assert result["log"]["capturing"] is False  # ログのポートがなくても、書き込みはできます
        assert (await call(client, "status"))["core"] == {"state": "running"}


async def test_reading(make_server: MakeServer) -> None:
    async with Client(make_server()) as client:
        assert (await call(client, "find_symbol", text="s_status"))["symbols"][0]["type"] == "demo_status_t"
        assert (await call(client, "read_memory", location="0x0", count=1, width=4))["rows"]
        assert (await call(client, "list_peripherals", text="can"))["total"] == 1
        assert "ECR" in (await call(client, "read_peripheral", name="CAN0", registers=["ECR"]))["registers"]
        assert (await call(client, "list_probes"))["probes"][0]["id"] == "SIM0001"
        assert (await call(client, "set_watchpoint", location="s_ticks"))["kind"] == "watchpoint"


async def test_log(make_server: MakeServer, board: Board) -> None:
    """デバッガとログを同時に使い、USB が抜けたあとも、集めた行を読めることを確かめます。"""
    async with Client(make_server(serial_port=board.port)) as client:
        assert (await call(client, "connect"))["log"]["capturing"] is True
        board.send("起動しました\n準備ができました\n残りの行\n")
        result = await call(client, "read_log", until="準備", wait_seconds=10)
        assert result["matched"] is True
        assert [line.split(" ")[2] for line in result["lines"]] == ["起動しました", "準備ができました"]

        board.unplug()
        await call(client, "read_log", until="来ない行", wait_seconds=10)
        rest = await call(client, "read_log", from_start=True)
        assert len(rest["lines"]) == 3
        assert "開けませんでした" in rest["error"]


async def test_first_read_starts_collecting(make_server: MakeServer, board: Board) -> None:
    async with Client(make_server(serial_port=board.port)) as client:
        assert "いま集め始めました" in (await call(client, "read_log"))["note"]
        assert (await call(client, "status"))["log"]["capturing"] is True
        assert (await call(client, "status"))["connected"] is False
        await call(client, "disconnect")
        assert (await call(client, "status"))["log"]["capturing"] is False


# -----------------------------------------------------------------------------
# うまくいかないとき
# -----------------------------------------------------------------------------

async def test_one_wrong_name_does_not_hide_the_others(make_server: MakeServer) -> None:
    async with Client(make_server()) as client:
        values = (await call(client, "read_variable", names=["s_ticks", "nothing"]))["variables"]
        assert "value" in values[0]
        assert "変数がありません" in values[1]["error"]
        assert "変数がありません" in await fail(client, "read_variable", names=["nothing"])


async def test_failure_reaches_the_model_with_the_reason(make_server: MakeServer, probe: SimProbe) -> None:
    async with Client(make_server()) as client:
        assert "先に halt" in await fail(client, "read_registers")
        assert "シリアルポート" in await fail(client, "read_log")
        await call(client, "disconnect")
        probe.busy = True
        assert "プローブを使っていないか" in await fail(client, "halt")


async def test_out_of_range_arguments_are_rejected(make_server: MakeServer) -> None:
    """引数の範囲は、チップに触る前に、MCP の側で確かめられます。"""
    async with Client(make_server()) as client:
        await fail(client, "wait_for_halt", seconds=1000)
        await fail(client, "read_memory", location="0x0", width=3)
        await fail(client, "read_variable", names=[])
        assert (await call(client, "status"))["connected"] is False


async def test_warning_when_the_flash_is_different(make_server: MakeServer, chip: SimChip, elf: Path) -> None:
    """ELF と違うプログラムが入っているときは、ELF を使った結果に警告が付きます。"""
    other = "demo-clang.elf" if "gcc" in elf.name else "demo-gcc.elf"
    chip.load(Firmware(FIXTURES / other).segments)
    async with Client(make_server()) as client:
        assert "違います" in (await call(client, "read_variable", names=["s_ticks"]))["warning"]
        assert "違います" in (await call(client, "halt"))["warning"]


# -----------------------------------------------------------------------------
# コマンドの引数
# -----------------------------------------------------------------------------

async def test_defaults() -> None:
    settings, verbose = parse_settings([])
    assert settings == Settings()
    assert not settings.allow_write and not verbose


async def test_relative_paths_become_absolute(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """pyOCD は途中で作業フォルダを変えることがあるので、パスは起動したときに絶対パスにしておきます。"""
    monkeypatch.chdir(tmp_path)
    settings, _ = parse_settings([
        "--elf", "build/a.elf", "--pack", "x.pack", "--target", "mcxn947vdf", "--serial-port", "COM3",
        "--baud-rate", "9600", "--frequency", "4000000", "--probe", "ABC", "--allow-write",
    ])
    assert settings == Settings(
        target="mcxn947vdf", pack=tmp_path / "x.pack", elf=tmp_path / "build" / "a.elf", probe="ABC",
        serial_port="COM3", baud_rate=9600, frequency=4_000_000, allow_write=True,
    )
