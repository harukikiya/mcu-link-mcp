"""デバッガとログの機能を、MCP のツールとして公開するモジュールです。

MCP とは
--------
MCP（Model Context Protocol）は、AI のアプリ（Claude Code など）と外部の道具をつなぐための決まりごと
（プロトコル）です。この MCP サーバーを登録すると、AI は「read_variable」などのツールを、
関数のように呼び出せるようになります。

このモジュールの役目
--------------------
中身の処理は debugger.py と serial_log.py にあります。ここでは、それを MCP のツールとして登録することと、
エラーを AI に伝わる形に変えることだけをしています（薄い殻）。

ツールの分け方
--------------
チップへの影響の大きさで 3 つに分け、注釈（annotations）で AI のアプリに伝えます。

- **読むだけ**（``READ_ONLY``）：プログラムの動きを変えません
- **動かし方を変える**（``CONTROL``）：止める、動かす、リセットする、など。チップの中身は書き換えません
- **書き換える**（``DESTRUCTIVE``）：メモリとフラッシュを書き換えます。``--allow-write`` を付けて
  起動したときだけ登録します

注意：標準出力に print() しないこと
-----------------------------------
stdio（標準入出力）でつなぐとき、標準出力は AI とのやり取り（JSON-RPC）専用の通り道です。
print() で何かを書くと、やり取りが壊れてしまいます。ログは必ず標準エラー出力に出します。
"""
from __future__ import annotations

import argparse
import contextlib
import logging
import os
import signal
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from mcu_link_mcp import __version__
from mcu_link_mcp.debugger import MAX_READ_BYTES, Debugger, ProbeFinder, find_connected_probes
from mcu_link_mcp.errors import McuLinkError
from mcu_link_mcp.serial_log import SerialLog
from mcu_link_mcp.settings import MCU_LINK_USB_ID, Settings

# -----------------------------------------------------------------------------
# 定数
# -----------------------------------------------------------------------------

#: 読むだけのツールの注釈です。アプリはこれを見て、確認なしで呼んでよいかなどを判断できます。
READ_ONLY: ToolAnnotations = ToolAnnotations(
    read_only_hint=True, idempotent_hint=True, open_world_hint=False,
)

#: 動かし方を変えるツールの注釈です（止める、動かす、など。中身は書き換えません）。
CONTROL: ToolAnnotations = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False,
)

#: チップの中身を書き換えるツールの注釈です。
DESTRUCTIVE: ToolAnnotations = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False,
)

#: 1 回の呼び出しで待てる時間（秒）の上限です。
MAX_WAIT_SECONDS: float = 60.0

#: 接続したときに AI へ渡す「使い方の説明」です。AI がツールを選ぶ手がかりになります。
INSTRUCTIONS: str = (
    "デバッグプローブ（MCU-Link など）でつながったマイコンを、調べたり動かしたりします。"
    "最初に status で様子を確かめてください。"
    "コアが要るツールは、つないでいなければ自動でつなぎます（動いているプログラムは止めません）。"
    "動かしたまま使えるもの：read_variable、read_memory、read_peripheral、read_log。"
    "止めてから使うもの：read_registers、backtrace、step。"
    "止めるには halt を使うか、set_breakpoint で場所を決めて wait_for_halt で待ちます。"
    "プログラムが応答しない、HardFault が疑わしいときは、halt してから diagnose_fault を使うと、"
    "原因の行まで分かります。"
    "起動のときのログを見るには、reset のあとに read_log（wait_seconds を指定）を使います。"
    "コアを止めている間は、通信の周期送信など、時間に関わる動きも止まります。調べ終えたら resume してください。"
    "作業が終わったときと、別のプログラム（make flash、pyocd、シリアルのターミナルなど）が"
    "プローブやシリアルポートを使う前には、disconnect で手放してください。"
    "結果に warning があるときは、ELF とフラッシュの中身が違うので、変数や行番号の結果を信用しないでください。"
)

#: ログの出力先の名前です。
log: logging.Logger = logging.getLogger("mcu-link-mcp")


# -----------------------------------------------------------------------------
# サーバー
# -----------------------------------------------------------------------------

def build_server(
    settings: Settings,
    find_probes: ProbeFinder = find_connected_probes,
) -> tuple[MCPServer, Callable[[], None]]:
    """ツールを登録した MCP サーバーを作ります。

    Args:
        settings: サーバーの設定です。
        find_probes: プローブを探す関数です。テストでは、シミュレートしたプローブを返すものに替えます。

    Returns:
        サーバーと、終わるときに呼ぶ関数（プローブとシリアルポートを手放します）です。
    """
    server = MCPServer(name="mcu-link", instructions=INSTRUCTIONS, version=__version__)
    debugger = Debugger(settings, find_probes)
    serial_log = SerialLog(settings.serial_port, settings.baud_rate)

    def release() -> None:
        # コアを止めたまま終わると、ボードが固まって見えます。必ず手放して、動かしてから終わります。
        serial_log.stop()
        debugger.disconnect()

    def start_log() -> None:
        # ログを集められなくても、デバッグはできます。失敗は status の log に出すだけにします。
        with contextlib.suppress(McuLinkError):
            serial_log.start(debugger.probe_id)

    def with_warning(result: dict[str, Any]) -> dict[str, Any]:
        # ELF を使った結果に、フラッシュの中身が違うという警告を添えます。
        warning: str | None = debugger.firmware_warning()
        return {**result, "warning": warning} if warning is not None else result

    def core_state() -> dict[str, Any]:
        return with_warning(debugger.core_state())

    _register_basic(server, settings, debugger, serial_log, start_log, release)
    _register_control(server, debugger, start_log, core_state)
    _register_stop_points(server, debugger, with_warning)
    _register_inspection(server, debugger, with_warning)
    _register_log(server, debugger, serial_log)
    if settings.allow_write:
        _register_writing(server, debugger, serial_log, start_log)
    return server, release


def _register_basic(server: MCPServer, settings: Settings, debugger: Debugger, serial_log: SerialLog,
                    start_log: Callable[[], None], release: Callable[[], None]) -> None:
    def full_status() -> dict[str, Any]:
        result: dict[str, Any] = debugger.status()
        result["log"] = serial_log.status()
        if not settings.allow_write:
            result["writing"] = (
                "flash と write_memory は使えません（使うには、サーバーに --allow-write を付けて起動します）"
            )
        return result

    @server.tool(annotations=READ_ONLY)
    def status() -> dict[str, Any]:
        """つなぎ方、コアの様子、ブレークポイント、ELF、ログの状態をまとめて返します。最初にこれを呼びます。

        つながっていないときに呼んでも、つなぎません。firmware の matches_flash が false のときは、
        チップに入っているプログラムが ELF と違います。
        """
        with _as_tool_error():
            return full_status()

    @server.tool(annotations=READ_ONLY)
    def list_probes() -> dict[str, Any]:
        """USB につながっているデバッグプローブの一覧を返します。

        プローブが見つからない、複数あってどれか分からない、というときに使います。
        """
        with _as_tool_error():
            return {"probes": debugger.list_probes()}

    @server.tool(annotations=CONTROL)
    def connect(
        mode: Annotated[
            Literal["attach", "halt", "under_reset"],
            Field(description="attach は動いているまま、halt は止めて、under_reset はリセットをかけたままつなぎます"),
        ] = "attach",
    ) -> dict[str, Any]:
        """プローブを開いてコアにつなぎ、シリアルポートのログも集め始めます。

        ふつうは、ほかのツールを呼べば自動でつながるので、要りません。止めた状態から始めたいとき（halt）や、
        プログラムがデバッグの端子をふさいでいて、ふつうにはつながらないとき（under_reset）に使います。
        電源を入れた直後はデバッグの口が閉じているチップでは、最初につなぐときに、リセットがかかることがあります。
        """
        with _as_tool_error():
            debugger.connect(mode)
            start_log()
            return full_status()

    @server.tool(annotations=CONTROL)
    def disconnect() -> dict[str, Any]:
        """プローブとシリアルポートを手放します。

        ブレークポイントを消し、止まっていたコアは動かします。作業が終わったときと、
        make flash・pyocd・make monitor など、別のプログラムが同じボードを使う前に呼びます。
        """
        with _as_tool_error():
            release()
            return {"connected": False}


def _register_control(server: MCPServer, debugger: Debugger, start_log: Callable[[], None],
                      core_state: Callable[[], dict[str, Any]]) -> None:
    @server.tool(annotations=CONTROL)
    def halt() -> dict[str, Any]:
        """コアを止めて、止まった場所（関数とソースの行）を返します。

        止めている間は、周期の処理や通信も止まります。
        """
        with _as_tool_error():
            debugger.halt()
            return core_state()

    @server.tool(annotations=CONTROL)
    def resume(
        wait_seconds: Annotated[
            float,
            Field(description="ブレークポイントなどで止まるのを待つ時間（秒）。0 なら、動かしてすぐに戻ります",
                  ge=0, le=MAX_WAIT_SECONDS),
        ] = 0,
    ) -> dict[str, Any]:
        """止まっているコアを動かします。

        wait_seconds を指定すると、ブレークポイントやウォッチポイントで止まるまで待ち、止まった場所を返します。
        止まらなければ、動いたままの状態（running）を返します。
        """
        with _as_tool_error():
            debugger.resume()
            if wait_seconds:
                debugger.wait_for_halt(wait_seconds)
            return core_state()

    @server.tool(annotations=READ_ONLY)
    def wait_for_halt(
        seconds: Annotated[float, Field(description="待つ時間の上限（秒）", gt=0, le=MAX_WAIT_SECONDS)] = 10,
    ) -> dict[str, Any]:
        """動いているコアが、ブレークポイントなどで止まるのを待ちます。時間切れなら、動いたままの状態を返します。"""
        with _as_tool_error():
            debugger.wait_for_halt(seconds)
            return core_state()

    @server.tool(annotations=CONTROL)
    def step(
        unit: Annotated[
            Literal["line", "over", "instruction"],
            Field(description="line はソースの 1 行（関数の呼び出しでは中に入る）、"
                              "over は 1 行（呼んだ関数は最後まで動かす）、instruction は 1 命令"),
        ] = "over",
        count: Annotated[int, Field(description="進める回数（1〜100）", ge=1, le=100)] = 1,
    ) -> dict[str, Any]:
        """止まっているコアを少しだけ進めて、止まった場所を返します。

        進めている間は、割り込みを受け付けません（over で呼んだ関数の中を除く）。
        """
        with _as_tool_error():
            debugger.step(unit, count)
            return core_state()

    @server.tool(annotations=CONTROL)
    def reset(
        halt: Annotated[
            bool,
            Field(description="true なら、プログラムの最初（リセットの関数）で止めます。"
                              "false なら、そのまま動かします"),
        ] = False,
    ) -> dict[str, Any]:
        """チップをリセットします。ブレークポイントとウォッチポイントは残ります。

        起動のときのログは、このあとに read_log（wait_seconds を指定）で読めます。
        起動の処理を調べるときは halt を true にして、ブレークポイントを置いてから resume します。
        """
        with _as_tool_error():
            start_log()
            debugger.reset(halt)
            return core_state()


def _register_stop_points(server: MCPServer, debugger: Debugger,
                          with_warning: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
    @server.tool(annotations=CONTROL)
    def set_breakpoint(
        location: Annotated[
            str, Field(description="関数の名前（main）、ファイルと行（exec.c:120）、番地（0x404）のどれか"),
        ],
    ) -> dict[str, Any]:
        """そこを実行しようとしたら止まるようにします。動いているときに置いても、すぐに効きます。

        置いたあとは、wait_for_halt（動いているとき）か resume（止まっているとき）で、止まるのを待ちます。
        フォールトの瞬間をつかまえたいときは、HardFault_Handler に置いて待ち、止まったら diagnose_fault を呼びます。
        同時に使える数には限りがあるので（Cortex-M33 で 8 個ほど）、使い終わったら remove_breakpoint で消してください。
        """
        with _as_tool_error():
            return with_warning(debugger.set_breakpoint(location))

    @server.tool(annotations=CONTROL)
    def set_watchpoint(
        location: Annotated[str, Field(description="変数（s_stats.runs、s_buffer[0]）か番地（0x20000000）")],
        access: Annotated[
            Literal["write", "read", "read_write"], Field(description="止まるきっかけ（書いた、読んだ、どちらでも）"),
        ] = "write",
        size: Annotated[
            Literal[1, 2, 4] | None, Field(description="見張る大きさ（バイト）。変数なら、省略すると変数の大きさです"),
        ] = None,
    ) -> dict[str, Any]:
        """変数が読み書きされたら止まるようにします。「この変数を、誰が書き換えているか」を調べるときに使います。

        止まる場所は、読み書きした命令のすぐ次です。見張れるのは 1・2・4 バイトまでで、同時に使えるのは 4 個ほどです。
        """
        with _as_tool_error():
            return with_warning(debugger.set_watchpoint(location, access, size))

    @server.tool(annotations=CONTROL)
    def remove_breakpoint(
        number: Annotated[
            int | None, Field(description="消すものの番号（status で分かります）。省略すると全部消します"),
        ] = None,
    ) -> dict[str, Any]:
        """ブレークポイントとウォッチポイントを消します。"""
        with _as_tool_error():
            return {"removed": debugger.remove_stop(number)}


def _register_inspection(server: MCPServer, debugger: Debugger,
                         with_warning: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
    @server.tool(annotations=READ_ONLY)
    def read_variable(
        names: Annotated[
            list[str],
            Field(description='変数の一覧（例：["s_stats", "s_buffer[0]", "s_current->mode"]）。'
                              "同じ名前の static 変数があるときは exec.c::s_stats のように書きます",
                  min_length=1, max_length=20),
        ],
    ) -> dict[str, Any]:
        """グローバル変数と static 変数を、C の型に沿って読みます。構造体はメンバーごと、列挙型は名前で返します。

        プログラムを止めずに読めます。ただし、動いている間に読んだ構造体は、途中で書き換わっていることがあります
        （そろった値が要るときは、halt してから読みます）。ローカル変数は backtrace の include_locals で読みます。
        """
        with _as_tool_error():
            values: list[dict[str, Any]] = []
            for name in names:
                try:
                    values.append(debugger.read_variable(name))
                except McuLinkError as exc:
                    # 1 つ間違えただけで、ほかの変数まで読めなくならないようにします。
                    values.append({"name": name, "error": str(exc)})
            if all("error" in value for value in values):
                raise McuLinkError(" / ".join(value["error"] for value in values))
            return with_warning({"variables": values})

    @server.tool(annotations=READ_ONLY)
    def read_memory(
        location: Annotated[str, Field(description="番地（0x20000000）か、名前（s_buffer、s_buffer+16、main）")],
        count: Annotated[int, Field(description="読む個数（width バイトで 1 個）", ge=1, le=MAX_READ_BYTES)] = 64,
        width: Annotated[Literal[1, 2, 4], Field(description="1 個の大きさ（バイト）。周辺レジスタは 4 にします")] = 1,
    ) -> dict[str, Any]:
        """メモリを読み、16 進数で返します。プログラムを止めずに読めます。

        変数なら read_variable、周辺レジスタなら read_peripheral のほうが、意味まで分かります。
        """
        with _as_tool_error():
            return with_warning(debugger.read_memory(location, count, width))

    @server.tool(annotations=READ_ONLY)
    def read_registers() -> dict[str, Any]:
        """CPU のレジスタを読みます。コアが止まっているときだけ使えます。"""
        with _as_tool_error():
            return with_warning(debugger.read_registers())

    @server.tool(annotations=READ_ONLY)
    def backtrace(
        include_locals: Annotated[
            bool, Field(description="true なら、それぞれの関数の引数とローカル変数も読みます"),
        ] = False,
    ) -> dict[str, Any]:
        """止まっている場所から main まで、関数の呼び出しを内側から順に返します。

        割り込みやフォールトの処理の中なら、割り込まれた場所（interrupted_by の付いた段）を越えてたどります。
        """
        with _as_tool_error():
            return with_warning(debugger.backtrace(include_locals))

    @server.tool(annotations=READ_ONLY)
    def diagnose_fault() -> dict[str, Any]:
        """HardFault などのフォールトの種類と、原因の場所を調べます。

        原因の場所では、関数、行、命令、そのときのレジスタとローカル変数が分かります。
        プログラムが止まったように見える、フォールトの関数で回り続けている、というときに、halt してから呼びます。
        """
        with _as_tool_error():
            return with_warning(debugger.diagnose_fault())

    @server.tool(annotations=READ_ONLY)
    def find_symbol(
        text: Annotated[str, Field(description="名前の一部（大文字・小文字は区別しません）", min_length=1)],
        limit: Annotated[int, Field(description="返す件数の上限（1〜200）", ge=1, le=200)] = 30,
    ) -> dict[str, Any]:
        """ELF の中の関数と変数を、名前の一部で探します。

        番地、型、ソースの場所が分かります。ボードがなくても使えます。
        """
        with _as_tool_error():
            found, total = debugger.firmware().search(text, limit)
            return {"total": total, "symbols": found}

    @server.tool(annotations=READ_ONLY)
    def list_peripherals(
        text: Annotated[
            str | None, Field(description="名前か説明の一部（can、uart など）。省略すると全部返します"),
        ] = None,
    ) -> dict[str, Any]:
        """チップの周辺回路（CAN、UART、GPIO など）の名前の一覧を返します。"""
        with _as_tool_error():
            return debugger.list_peripherals(text)

    @server.tool(annotations=CONTROL)
    def read_peripheral(
        name: Annotated[str, Field(description="周辺回路の名前（CAN0、LPUART4 など）")],
        registers: Annotated[
            list[str] | None,
            Field(description='レジスタの名前（例：["ECR", "MCR"]。MB0_* のように * も使えます）。'
                              "省略すると、値は読まずに、レジスタの一覧を返します"),
        ] = None,
        allow_side_effects: Annotated[
            bool,
            Field(description="true なら、読むと中身が変わるレジスタも読みます"
                              "（プログラムの動きに影響することがあります）"),
        ] = False,
    ) -> dict[str, Any]:
        """周辺回路のレジスタを、ビットの意味に分けて読みます。プログラムを止めずに読めます。

        読むだけで印が消えるレジスタ（CAN の ESR1 など）は、ふだんは読まずに skipped で知らせます。
        デバッガが読むと、プログラムがその印を見られなくなるためです。
        SVD に書かれていない影響（UART の DATA を読むと、受信した文字が 1 つ減る、など）は見分けられないので、
        データのレジスタは読まないでください。
        """
        with _as_tool_error():
            return debugger.read_peripheral(name, registers, allow_side_effects)


def _register_log(server: MCPServer, debugger: Debugger, serial_log: SerialLog) -> None:
    @server.tool(annotations=READ_ONLY)
    def read_log(
        wait_seconds: Annotated[
            float,
            Field(description="待つ時間（秒）。until があれば、当てはまる行が来たところで終わります。"
                              "なければ、この時間に届いた行をすべて返します", ge=0, le=MAX_WAIT_SECONDS),
        ] = 0,
        until: Annotated[str | None, Field(description="待つ行の正規表現（例：起動しました）")] = None,
        lines: Annotated[
            int, Field(description="返す行の数の上限（1〜500）。多いときは新しいほうを返します", ge=1, le=500),
        ] = 100,
        from_start: Annotated[
            bool, Field(description="true なら、前に読んだ行も含めて、覚えている行をすべて対象にします"),
        ] = False,
    ) -> dict[str, Any]:
        """ファームウェアが UART に出したログ（MCU-Link の VCOM）を読みます。前に読んだ続きから返します。

        connect・reset・flash か、このツールを最初に呼んだときから、裏で集め続けています
        （それより前のログは読めません）。ほかのツールを使っている間に出たログも、あとから読めます。
        ログだけなら、デバッガをつながなくても読めます。
        """
        with _as_tool_error():
            started: bool = not serial_log.running
            try:
                serial_log.start(debugger.probe_id)
            except McuLinkError as exc:
                # ポートが使えなくなっても（USB が抜けたときなど）、それまでに集めた行は返します。
                collected: dict[str, Any] = serial_log.read(limit=lines, until=until, from_start=from_start)
                if not collected["lines"]:
                    raise
                return {**collected, "error": str(exc)}
            result: dict[str, Any] = serial_log.read(
                limit=lines, wait_seconds=wait_seconds, until=until, from_start=from_start,
            )
            if started and not result["lines"]:
                result["note"] = "いま集め始めました。wait_seconds を指定するか、少しあとにもう一度呼んでください。"
            return result


def _register_writing(server: MCPServer, debugger: Debugger, serial_log: SerialLog,
                      start_log: Callable[[], None]) -> None:
    @server.tool(annotations=DESTRUCTIVE)
    def write_memory(
        location: Annotated[str, Field(description="番地（0x20000000）か、変数（s_request、s_stats.runs）")],
        values: Annotated[list[int], Field(description="書く値（width バイトずつ）", min_length=1, max_length=256)],
        width: Annotated[Literal[1, 2, 4], Field(description="1 個の大きさ（バイト）。変数の型に合わせます")] = 4,
    ) -> dict[str, Any]:
        """RAM を書き換えます。書く前の値も返すので、元に戻せます。

        変数を変えて動きを試すとき（異常の状態を作る、など）に使います。
        RAM の外（フラッシュ、周辺レジスタ）には書けません。リセットすると、起動の処理が変数を初期値に戻します。
        """
        with _as_tool_error():
            return debugger.write_memory(location, values, width)

    @server.tool(annotations=DESTRUCTIVE)
    def flash(
        elf: Annotated[
            str | None, Field(description="書き込む ELF のパス。省略すると、サーバーの設定（--elf）の ELF です"),
        ] = None,
    ) -> dict[str, Any]:
        """ELF をフラッシュに書き込み、読み直して確かめてから、リセットして動かします。

        いま入っているプログラムは消えます。ブレークポイントも消えます。
        起動のときのログは、このあとに read_log で読めます。
        """
        with _as_tool_error():
            start_log()
            result: dict[str, Any] = debugger.flash(Path(elf).resolve() if elf is not None else None)
            result["log"] = serial_log.status()
            return result


@contextlib.contextmanager
def _as_tool_error() -> Iterator[None]:
    """想定内の失敗を ToolError に変えて、メッセージを AI に届けます。

    ToolError 以外の例外が起きると、MCP の SDK はそれを「予期しない故障」として扱い、
    AI には「ツールの実行でエラーが起きた」としか伝えません（内部の情報を漏らさないためです）。
    「プローブが見つからない」のような想定内の失敗は、理由と直し方を AI に伝えたいので、
    ここで ToolError に変えています。
    """
    try:
        yield
    except McuLinkError as exc:
        raise ToolError(str(exc)) from exc


# -----------------------------------------------------------------------------
# コマンドとして起動したときの入口
# -----------------------------------------------------------------------------

def parse_settings(argv: list[str] | None = None) -> tuple[Settings, bool]:
    """コマンドラインの引数を読みます。

    Args:
        argv: コマンドラインの引数です。テストのとき以外は省略します（実際の引数を使います）。

    Returns:
        サーバーの設定と、詳しいログを出すかどうかです。
    """
    parser = argparse.ArgumentParser(
        prog="mcu-link-mcp",
        description="MCU-Link などのデバッグプローブを、AI エージェントから扱うための MCP サーバー",
    )
    parser.add_argument(
        "--target", default=None,
        help="pyOCD のターゲットの名前（例：mcxn947vdf）。省略すると、プローブが名乗る名前から探します",
    )
    parser.add_argument("--pack", type=Path, default=None, help="チップの CMSIS-Pack（.pack）のパス")
    parser.add_argument(
        "--elf", type=Path, default=None, help="ビルドしたファームウェアの ELF。関数や変数の名前を使うのに要ります",
    )
    parser.add_argument("--probe", default=None, help="使うプローブの ID（の一部）。プローブが複数あるときに指定します")
    parser.add_argument(
        "--serial-port", default=MCU_LINK_USB_ID,
        help=f"ログを読むシリアルポート。USB の ID か、ポートの名前（既定: {MCU_LINK_USB_ID}。MCU-Link の VCOM）",
    )
    parser.add_argument("--baud-rate", type=int, default=115200, help="シリアルポートの速さ（既定: 115200）")
    parser.add_argument("--frequency", type=int, default=None, help="SWD の速さ（Hz。省略すると pyOCD の既定）")
    parser.add_argument(
        "--allow-write", action="store_true",
        help="フラッシュとメモリを書き換えるツール（flash、write_memory）を使えるようにします",
    )
    parser.add_argument("--verbose", action="store_true", help="pyOCD の詳しいログを、標準エラー出力に出します")
    args = parser.parse_args(argv)
    settings = Settings(
        target=args.target,
        # いまのフォルダからの相対パスで受け取り、絶対パスにしておきます。
        pack=args.pack.resolve() if args.pack is not None else None,
        elf=args.elf.resolve() if args.elf is not None else None,
        probe=args.probe,
        serial_port=args.serial_port,
        baud_rate=args.baud_rate,
        frequency=args.frequency,
        allow_write=args.allow_write,
    )
    return settings, args.verbose


def main(argv: list[str] | None = None, find_probes: ProbeFinder = find_connected_probes) -> None:
    """コマンドラインの引数を読み、stdio でサーバーを起動します。

    Args:
        argv: コマンドラインの引数です。テストのとき以外は省略します（実際の引数を使います）。
        find_probes: プローブを探す関数です。テストのとき以外は省略します。
    """
    settings, verbose = parse_settings(argv)
    # 標準出力は AI とのやり取り専用です。ログは必ず標準エラー出力へ出します。
    logging.basicConfig(
        stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    logging.getLogger("pyocd").setLevel(logging.INFO if verbose else logging.WARNING)
    log.info("target: %s / pack: %s / elf: %s / serial: %s / 書き換え: %s", settings.target, settings.pack,
             settings.elf, settings.serial_port, "できる" if settings.allow_write else "できない")

    # ボードがつながっていなくても起動はします（AI のアプリが先に起動することもあるため）。
    # その場合は、ツールを呼んだときに「プローブが見つかりません」というエラーを返します。
    server, release = build_server(settings, find_probes)
    clean_up: Callable[[], None] = _release_on_exit(release)
    try:
        server.run()  # 既定は stdio（標準入出力）でつなぎます。標準入力が閉じると終わります
    finally:
        clean_up()


def _release_on_exit(release: Callable[[], None]) -> Callable[[], None]:
    """終わるように頼まれたとき（シグナル）にも、プローブを手放してから終わるようにします。

    何もしないで終わると、コアが止まったまま残り、ボードが固まって見えます。

    Args:
        release: プローブとシリアルポートを手放す関数です。

    Returns:
        ふつうに終わるときに呼ぶ関数です。中身は同じです。
    """
    # SIGHUP（端末が閉じた）は、Windows にはありません。
    signals: list[int] = [
        getattr(signal, name) for name in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, name)
    ]

    def clean_up() -> None:
        for number in signals:
            signal.signal(number, signal.SIG_IGN)  # 後片付けの途中で、もう一度頼まれても割り込ませません
        release()

    def on_signal(_number: int, _frame: object) -> None:
        clean_up()
        # sys.exit では終われません。標準入力を待っているスレッドが、次の入力が来るまで残るためです。
        os._exit(0)

    for number in signals:
        signal.signal(number, on_signal)
    return clean_up


if __name__ == "__main__":
    main()
