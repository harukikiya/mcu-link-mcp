"""実際にコマンドとしてサーバーを起動し、stdio（標準入出力）でつないで確かめるテストです。

test_server.py はメモリの中でつなぎますが、こちらは Claude Code と同じように、別のプロセスとして起動します。
次のような失敗は、このテストでしか見つかりません。

- 標準出力に余計なものを書いて、MCP のやり取りを壊す（pyOCD は、書き込みの進み具合を標準出力に出そうとします）
- 終わるように頼んでも終わらない、または、コアを止めたまま終わる
"""
from __future__ import annotations

import json
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from mcp import StdioServerParameters
from mcp.client import Client

ROOT: Path = Path(__file__).resolve().parent.parent

#: シミュレートしたチップにつないだサーバーを起動するコマンドです。
COMMAND: list[str] = [sys.executable, "-m", "tests.sim", "--serial-port", "/dev/none", "--allow-write"]


@pytest.mark.anyio
async def test_server_works_over_stdio() -> None:
    params = StdioServerParameters(command=COMMAND[0], args=COMMAND[1:], cwd=ROOT)
    async with Client(params) as client:
        tools = await client.list_tools()
        flashed = await client.call_tool("flash", {})
        stopped = await client.call_tool("halt", {})
    assert "read_variable" in {tool.name for tool in tools.tools}
    assert not flashed.is_error, flashed.content[0].text
    assert stopped.structured_content is not None
    assert stopped.structured_content["state"] == "halted"


class RunningServer:
    """別のプロセスで動いているサーバーです。JSON-RPC の 1 行ずつのやり取りを、直に行います。"""

    def __init__(self) -> None:
        self.process = subprocess.Popen(
            COMMAND, cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"},
        })
        self.send({"method": "notifications/initialized"})

    def send(self, message: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        self.process.stdin.flush()

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert self.process.stdout is not None
        self.send({"id": 1, "method": method, "params": params})
        # 標準出力に出るのは JSON-RPC だけなので、どの行も JSON として読めるはずです。
        return json.loads(self.process.stdout.readline())


@pytest.fixture
def running() -> Iterator[RunningServer]:
    server = RunningServer()
    with server.process:  # 終わりに、つないだパイプを閉じます
        yield server
        server.process.kill()


def test_flashing_writes_nothing_else_to_stdout(running: RunningServer) -> None:
    """pyOCD の進み具合の表示が標準出力に出ると、次の行が JSON として読めなくなり、ここで失敗します。"""
    other = ROOT / "tests" / "fixtures" / "demo-clang.elf"
    result = running.request("tools/call", {"name": "flash", "arguments": {"elf": str(other)}})
    assert result["result"]["structuredContent"]["verified"] is True


@pytest.mark.parametrize("ending", ["close", "SIGINT", "SIGTERM", "SIGHUP"])
def test_core_is_left_running_at_exit(running: RunningServer, ending: str) -> None:
    """どんな終わり方でも、止めていたコアを動かして、プローブを手放してから、すぐに終わります。"""
    if ending != "close" and sys.platform == "win32":
        pytest.skip("Windows では、シグナルで後片付けを頼めません")
    result = running.request("tools/call", {"name": "halt", "arguments": {}})
    assert result["result"]["structuredContent"]["state"] == "halted"

    process = running.process
    assert process.stdin is not None and process.stderr is not None
    if ending == "close":
        process.stdin.close()
    else:
        process.send_signal(getattr(signal, ending))
    assert process.wait(timeout=10) == 0
    assert "プローブを手放しました（コアは動作中）" in process.stderr.read().decode()
