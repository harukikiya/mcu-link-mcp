"""debugger.py のテストです。本物の pyOCD を、シミュレートしたチップにつないで確かめます。

pyOCD の知らないとはまる決まりごと（debugger.py の先頭にまとめてあります）は、どれもここで確かめています。
"""
from __future__ import annotations

import os
import shutil
import struct
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mcu_link_mcp import debugger as debugger_module
from mcu_link_mcp.debugger import Debugger
from mcu_link_mcp.errors import McuLinkError
from mcu_link_mcp.firmware import Firmware
from mcu_link_mcp.peripherals import side_effect_register

from .conftest import FIXTURES, line_of
from .sim.chip import CAN0, CAN0_ESR1, FP_COMP0, WATCH_FUNCTIONS, SimChip
from .sim.probe import SimProbe

MakeDebugger = Callable[..., Debugger]


def run_until_ready(debugger: Debugger, chip: SimChip) -> None:
    """起動の処理が終わって、周期の処理が 2 回以上動くまで進めます。"""
    debugger.connect()
    while debugger.read_variable("s_status.count")["value"] not in range(2, 1000):
        chip.run(500)


def stop_at(debugger: Debugger, location: str) -> dict[str, Any]:
    """そこにブレークポイントを置き、止まるまで待って、止まった場所を返します。"""
    debugger.set_breakpoint(location)
    debugger.resume()
    assert debugger.wait_for_halt(5)
    return debugger.core_state()


def crash(debugger: Debugger, chip: SimChip) -> None:
    """わざと存在しない番地を読ませて、HardFault_Handler で止めます。"""
    run_until_ready(debugger, chip)
    debugger.write_memory("g_fault_request", [1], 4)
    assert stop_at(debugger, "HardFault_Handler")["exception"] == "HardFault"


# -----------------------------------------------------------------------------
# つなぐ・手放す
# -----------------------------------------------------------------------------

def test_list_probes(debugger: Debugger) -> None:
    assert debugger.list_probes() == [
        {"id": "SIM0001", "name": "Sim MCU-LINK SIMULATED CMSIS-DAP", "board": "Sim FRDM-SIM947", "chip": "sim947vdft"},
    ]


def test_status_does_not_connect(debugger: Debugger) -> None:
    result = debugger.status()
    assert result["connected"] is False
    assert not debugger.connected


def test_first_use_connects_without_stopping(debugger: Debugger, chip: SimChip) -> None:
    """コアが要る操作をすると自動でつながり、動いているプログラムは止まりません。"""
    debugger.read_variable("s_ticks")
    result = debugger.status()
    assert result["connected"] is True
    assert result["target"] == "sim947vdf"  # プローブの答え（sim947vdft）から、pack の中の名前を選びます
    assert result["core"] == {"state": "running"}
    assert result["firmware"]["matches_flash"] is True
    assert not chip.halted


def test_connect_and_halt(debugger: Debugger, chip: SimChip) -> None:
    debugger.connect("halt")
    assert chip.halted


def test_under_reset_needs_a_new_connection(debugger: Debugger) -> None:
    debugger.connect()
    with pytest.raises(McuLinkError, match="先に disconnect"):
        debugger.connect("under_reset")


def test_disconnect_leaves_the_program_running(debugger: Debugger, chip: SimChip) -> None:
    """手放すときは、ブレークポイントを消して、止まっていたコアを動かします。残すと、ボードが固まって見えます。"""
    debugger.connect("halt")
    debugger.set_breakpoint("demo_step")
    debugger.disconnect()
    assert not debugger.connected
    assert not chip.halted
    executed = chip.executed
    chip.run(2000)
    assert not chip.halted and chip.executed == executed + 2000


def test_no_probe(make_debugger: MakeDebugger) -> None:
    with pytest.raises(McuLinkError, match="見つかりません"):
        make_debugger(probes=[]).connect()


def test_locked_chip_is_not_erased(debugger: Debugger) -> None:
    """pyOCD の既定では、ロックされたチップを全消去して開けます。つないだだけで消えないように、止めてあります。"""
    debugger.connect()
    assert debugger._session is not None
    assert debugger._session.options.get("auto_unlock") is False


def test_two_probes(make_debugger: MakeDebugger, chip: SimChip) -> None:
    probes = [SimProbe(chip, "SIM0001"), SimProbe(chip, "SIM0002")]
    with pytest.raises(McuLinkError, match="SIM0001.*SIM0002.*--probe"):
        make_debugger(probes=probes).connect()
    chosen = make_debugger(probes=probes, probe="0002")
    chosen.connect()
    assert chosen.probe_id == "SIM0002"


@pytest.mark.parametrize("target", [None, "sim947vdf"])
def test_probe_in_use(make_debugger: MakeDebugger, probe: SimProbe, target: str | None) -> None:
    """ほかのプログラムがプローブを使っているときは、そう書いて知らせます。"""
    probe.busy = True
    debugger = make_debugger(target=target)
    assert "開けません" in debugger.list_probes()[0]["note"]
    with pytest.raises(McuLinkError, match="プローブを使っていないか"):
        debugger.connect()
    probe.busy = False
    debugger.connect()
    assert debugger.connected


def test_missing_pack(make_debugger: MakeDebugger, tmp_path: Path) -> None:
    with pytest.raises(McuLinkError, match="--pack"):
        make_debugger(pack=tmp_path / "none.pack").connect()


def test_unknown_target(make_debugger: MakeDebugger) -> None:
    """知らない名前を pyOCD に渡すと、pack の一覧をホームのフォルダに書くので、渡す前に止めます。"""
    with pytest.raises(McuLinkError, match="似た名前：.*sim947vdf"):
        make_debugger(target="sim947abc").connect()
    with pytest.raises(McuLinkError, match="CMSIS-Pack を渡す"):
        make_debugger(target="nothing").connect()


def test_unplugged_probe_can_be_reconnected(debugger: Debugger, probe: SimProbe) -> None:
    debugger.connect("halt")
    probe.unplugged = True
    with pytest.raises(McuLinkError, match="通信が切れました"):
        debugger.core_state()
    assert not debugger.connected
    probe.unplugged = False
    assert debugger.core_state()["state"] in ("running", "halted")


# -----------------------------------------------------------------------------
# 止める・動かす
# -----------------------------------------------------------------------------

def test_halt_and_resume(debugger: Debugger, chip: SimChip) -> None:
    debugger.halt()
    state = debugger.core_state()
    assert (state["state"], state["reason"]) == ("halted", "requested")
    assert state["source"].startswith(("demo.c:", "lib/checksum.c:"))
    debugger.resume()
    assert debugger.core_state() == {"state": "running"}
    assert not chip.halted


def test_breakpoint_works_while_running(debugger: Debugger, chip: SimChip) -> None:
    """pyOCD は、置いたブレークポイントを次に動かすときまで回路に書きません。動作中でも効くことを確かめます。"""
    debugger.connect()
    placed = debugger.set_breakpoint("demo_scale")
    assert placed["source"] == f"demo.c:{line_of('DEMO_SCALE_RETURN') - 1}"
    assert debugger.wait_for_halt(5)
    state = debugger.core_state()
    assert state["reason"] == "breakpoint"
    assert state["hit"] == [placed["number"]]
    assert state["address"] == placed["address"]


def test_resume_leaves_the_breakpoint(debugger: Debugger, chip: SimChip) -> None:
    """止まっている番地のブレークポイントに、動かしてすぐにまた当たらず、1 周してから当たることを確かめます。"""
    stop_at(debugger, f"demo.c:{line_of('DEMO_COUNT_UP')}")
    first = debugger.read_variable("s_status.count")["value"]
    debugger.resume()
    assert debugger.wait_for_halt(5)
    assert debugger.core_state()["reason"] == "breakpoint"
    assert debugger.read_variable("s_status.count")["value"] == first + 1


def test_resume_skips_a_breakpoint_instruction(debugger: Debugger, chip: SimChip) -> None:
    """プログラムの中の BKPT 命令で止まったときも、そこを越えて動かせます。"""
    run_until_ready(debugger, chip)
    debugger.write_memory("s_word.word", [0], 4)  # main は、この値が 0 だと BKPT 命令を実行します
    assert debugger.wait_for_halt(5)
    assert debugger.core_state()["reason"] == "breakpoint"
    debugger.write_memory("s_word.word", [1], 4)
    debugger.resume()
    chip.run(2000)
    assert debugger.core_state() == {"state": "running"}


def test_wait_for_halt_times_out(debugger: Debugger) -> None:
    debugger.connect()
    assert debugger.wait_for_halt(0.05) is False


def test_waiting_ends_when_disconnected(debugger: Debugger, monkeypatch: pytest.MonkeyPatch) -> None:
    """待っている間に手放したら、つなぎ直さずにやめます。つなぎ直すと、手放したプローブをまた使ってしまいます。"""
    debugger.connect()
    monkeypatch.setattr(debugger_module.time, "sleep", lambda _seconds: debugger.disconnect())
    with pytest.raises(McuLinkError, match="待つのをやめました"):
        debugger.wait_for_halt(5)
    assert not debugger.connected


def test_sleeping_core_can_be_halted(debugger: Debugger, chip: SimChip) -> None:
    """割り込みを待って眠っているコア（WFI）も、止められます。"""
    run_until_ready(debugger, chip)
    chip.registers[0xE000E010] = 0  # SysTick を止めて、起こすものをなくします
    address, _ = debugger.firmware().resolve_data("g_sleep_request", chip.peek)
    chip.poke(address, b"\x01")
    ticks, _ = debugger.firmware().resolve_data("s_ticks", chip.peek)
    chip.poke(ticks, struct.pack("<I", 5000))  # 周期の処理を 1 回だけ動かします
    chip.run(3000)
    assert debugger.core_state() == {"state": "sleeping"}
    debugger.halt()
    assert debugger.core_state()["function"].startswith("demo_step")


# -----------------------------------------------------------------------------
# 進める
# -----------------------------------------------------------------------------

def test_step_over_and_into(debugger: Debugger) -> None:
    call = line_of("DEMO_CALL_SCALE")
    state = stop_at(debugger, f"demo.c:{call}")
    assert state["source"] == f"demo.c:{call}"
    debugger.step("over")  # demo_scale の中には入らずに、次の行へ
    assert debugger.core_state()["source"] == f"demo.c:{call + 2}"

    debugger.resume()
    assert debugger.wait_for_halt(5)
    debugger.step("line")  # 今度は、demo_scale の中に入る
    inside = line_of("DEMO_SCALE_RETURN")
    assert debugger.core_state()["source"] == f"demo.c:{inside - 1}"
    debugger.step("line")
    assert debugger.core_state()["source"] == f"demo.c:{inside}"
    while debugger.core_state()["function"].startswith("demo_scale"):
        debugger.step("line")  # 関数の終わりから、呼んだ側に戻る
    assert debugger.core_state()["source"] == f"demo.c:{call}"


def test_step_instruction_from_a_breakpoint(debugger: Debugger) -> None:
    before = stop_at(debugger, "demo_scale")
    debugger.step("instruction")
    after = debugger.core_state()
    assert int(after["address"], 16) - int(before["address"], 16) in (2, 4)


def test_step_stops_at_another_breakpoint(debugger: Debugger) -> None:
    """呼んだ関数の中にブレークポイントがあれば、over でもそこで止まり、残りの回数は進めません。"""
    debugger.connect()
    inner = debugger.set_breakpoint("demo_scale")
    stop_at(debugger, f"demo.c:{line_of('DEMO_CALL_SCALE')}")
    debugger.step("over", 5)
    assert debugger.core_state()["hit"] == [inner["number"]]


def test_steps_end_at_a_breakpoint(debugger: Debugger) -> None:
    """何行も進めるときも、ブレークポイントのある行に着いたら、そこでやめます。"""
    line = line_of("DEMO_CALL_SCALE")
    stop_at(debugger, f"demo.c:{line}")
    debugger.set_breakpoint(f"demo.c:{line_of('DEMO_COUNT_UP')}")
    debugger.step("over", 50)
    assert debugger.core_state()["source"] == f"demo.c:{line_of('DEMO_COUNT_UP')}"


def test_watchpoint_is_noticed_while_stepping(debugger: Debugger) -> None:
    """1 行進めている間や、ブレークポイントを越える 1 命令で変数に触ったときも、見逃しません。"""
    count = line_of("DEMO_COUNT_UP")
    stop_at(debugger, f"demo.c:{count}")
    watch = debugger.set_watchpoint("s_status.count", "read_write")
    debugger.step("over")
    state = debugger.core_state()
    assert (state["reason"], state["hit"], state["source"]) == ("watchpoint", [watch["number"]], f"demo.c:{count}")

    # いま止まっている、変数に触る命令のすぐ次から 1 命令ずつ進めて、書き込む命令の手前にブレークポイントを置きます。
    while True:
        before = debugger.core_state()["address"]
        debugger.step("instruction")
        if debugger.core_state()["reason"] == "watchpoint":
            break
    debugger.remove_stop()
    debugger.set_breakpoint(before)
    debugger.set_watchpoint("s_status.count")
    debugger.resume()
    assert debugger.wait_for_halt(5)
    assert debugger.core_state()["reason"] == "breakpoint"
    debugger.resume()
    assert debugger.core_state()["reason"] == "watchpoint"


def test_step_needs_a_halted_core(debugger: Debugger) -> None:
    debugger.connect()
    with pytest.raises(McuLinkError, match="先に halt"):
        debugger.step()


def test_step_in_an_endless_line(debugger: Debugger, chip: SimChip, monkeypatch: pytest.MonkeyPatch) -> None:
    """1 行の中で回り続けていたら、時間切れで知らせます（ずっと待ち続けないようにするためです）。"""
    crash(debugger, chip)
    monkeypatch.setattr(debugger_module, "_STEP_TIMEOUT", 0.05)
    with pytest.raises(McuLinkError, match="次の行に移りません"):
        debugger.step("line")


# -----------------------------------------------------------------------------
# リセット
# -----------------------------------------------------------------------------

def test_reset_runs_even_if_the_pack_halts(debugger: Debugger, chip: SimChip) -> None:
    """NXP の pack のリセットの手順は、頼んでいなくてもコアを止めます。動き出していることを確かめます。"""
    run_until_ready(debugger, chip)
    before = debugger.read_variable("s_ticks")["value"]
    debugger.reset()
    assert debugger.core_state() == {"state": "running"}
    chip.run(3000)
    assert debugger.read_variable("s_ticks")["value"] <= max(before, 10)


def test_reset_and_halt(debugger: Debugger, chip: SimChip) -> None:
    """リセットの前に止まっていた理由（ブレークポイント）が残って、混ざらないことも確かめます。"""
    stop_at(debugger, "demo_step")
    debugger.reset(halt=True)
    state = debugger.core_state()
    assert (state["state"], state["reason"], state["function"]) == ("halted", "reset", "Reset_Handler")


@pytest.mark.parametrize("settings", [{}, {"pack": None, "target": "cortex_m"}], ids=["pack", "generic"])
def test_nothing_is_missed_right_after_reset(
    make_debugger: MakeDebugger, chip: SimChip, settings: dict[str, Any],
) -> None:
    """起動してすぐの場所でも、置いてあったブレークポイントやウォッチポイントで止まることを確かめます。

    リセットの手順がコアを止める pack と、止めない一般のターゲットの、両方で確かめます。
    """
    debugger = make_debugger(**settings)
    run_until_ready(debugger, chip)
    entry = debugger.set_breakpoint("Reset_Handler")
    watch = debugger.set_watchpoint("s_status.count")  # 起動の処理が、初期値を書きます
    debugger.reset()
    assert debugger.wait_for_halt(5)
    assert debugger.core_state()["hit"] == [entry["number"]]
    debugger.resume()
    assert debugger.wait_for_halt(5)
    state = debugger.core_state()
    assert state["hit"] == [watch["number"]]
    assert state["function"].startswith("Reset_Handler")


@pytest.mark.parametrize("halt", [False, True])
def test_stop_points_survive_reset(debugger: Debugger, chip: SimChip, halt: bool) -> None:
    """pack の手順がウォッチポイントを消しても、リセットのあとで効くことを確かめます。"""
    run_until_ready(debugger, chip)
    step = debugger.set_breakpoint("demo_step")
    watch = debugger.set_watchpoint("s_status.count")
    debugger.reset(halt)
    if halt:
        debugger.resume()
    hits: list[int] = []
    for _ in range(3):
        assert debugger.wait_for_halt(5)
        hits += debugger.core_state()["hit"]
        debugger.resume()
    # 起動の処理が変数に初期値を書いて、周期の処理が呼ばれて、その中で変数を書き換えます。
    assert hits == [watch["number"], step["number"], watch["number"]]


# -----------------------------------------------------------------------------
# ブレークポイントとウォッチポイント
# -----------------------------------------------------------------------------

def test_same_place_twice(debugger: Debugger) -> None:
    first = debugger.set_breakpoint("demo_step")
    assert debugger.set_breakpoint(first["address"])["number"] == first["number"]
    watch = debugger.set_watchpoint("s_ticks")
    assert debugger.set_watchpoint(watch["address"])["number"] == watch["number"]
    assert debugger.set_watchpoint("s_ticks", "read")["number"] != watch["number"]
    assert len(debugger.status()["breakpoints"]) == 3


def test_line_shared_by_two_functions(debugger: Debugger, chip: SimChip) -> None:
    """1 行のコードが 2 つの関数に埋め込まれているときは、両方に置きます。片方と重なるものを消しても、残ります。"""
    both = debugger.set_breakpoint(f"demo.c:{line_of('DEMO_INLINE')}")
    assert {place["function"].split("+")[0] for place in both["places"]} == {"demo_step", "main"}
    single = debugger.set_breakpoint(both["places"][0]["address"])
    debugger.remove_stop(single["number"])
    stopped: set[str] = set()
    for _ in range(2):
        debugger.resume()
        assert debugger.wait_for_halt(5)
        state = debugger.core_state()
        assert state["hit"] == [both["number"]]
        stopped.add(state["function"].split("+")[0])
    assert stopped == {"demo_step", "main"}


def test_too_many_breakpoints(debugger: Debugger) -> None:
    for address in range(0x400, 0x410, 2):
        debugger.set_breakpoint(hex(address))
    with pytest.raises(McuLinkError, match="同時に使えるのは 8 個"):
        debugger.set_breakpoint("main")
    debugger.remove_stop(1)
    debugger.set_breakpoint("main")


def test_remove_breakpoints(debugger: Debugger, chip: SimChip) -> None:
    first = debugger.set_breakpoint("demo_step")["number"]
    second = debugger.set_breakpoint("demo_scale")["number"]
    with pytest.raises(McuLinkError, match=f"いまあるもの：{first}、{second}"):
        debugger.remove_stop(99)
    assert debugger.remove_stop(first) == [first]
    assert debugger.remove_stop() == [second]
    assert debugger.remove_stop() == []
    assert all(not chip.registers.get(FP_COMP0 + 4 * index, 0) & 1 for index in range(8))


def test_watchpoint_finds_the_writer(debugger: Debugger, chip: SimChip) -> None:
    run_until_ready(debugger, chip)
    placed = debugger.set_watchpoint("s_ticks")
    assert (placed["size"], placed["access"]) == (4, "write")
    debugger.resume()
    assert debugger.wait_for_halt(5)
    state = debugger.core_state()
    assert (state["reason"], state["exception"], state["hit"]) == ("watchpoint", "SysTick", [placed["number"]])
    assert state["function"].startswith("SysTick_Handler")
    assert debugger.core_state() == state  # 当たった印は、チップからは一度しか読めません


def test_watchpoint_limits(debugger: Debugger, chip: SimChip) -> None:
    debugger.connect()
    with pytest.raises(McuLinkError, match="1・2・4 バイト"):
        debugger.set_watchpoint("s_status")
    with pytest.raises(McuLinkError, match="1・2・4 バイト"):
        debugger.set_watchpoint("0x20000001", size=4)
    for index in range(4):
        debugger.set_watchpoint(f"s_ring[{index}]", "read")
    with pytest.raises(McuLinkError, match="同時に使えるのは 4 個"):
        debugger.set_watchpoint("s_ring[4]")
    debugger.remove_stop()
    assert all(not chip.registers.get(address, 0) & 0xF for address in WATCH_FUNCTIONS)


# -----------------------------------------------------------------------------
# 読む
# -----------------------------------------------------------------------------

def test_read_struct_while_running(debugger: Debugger, chip: SimChip) -> None:
    run_until_ready(debugger, chip)
    result = debugger.read_variable("s_status")
    assert result["type"] == "demo_status_t"
    label = result["value"].pop("label")
    assert label.endswith('("sensor")')
    assert result["value"].pop("count") >= 2
    assert result["value"] == {
        "temperature_raw": -40, "mode": "DEMO_MODE_RUN (1)", "flags": {"enabled": 1, "level": 5}, "ratio": 0.5,
    }
    assert not chip.halted


def test_read_pointers(debugger: Debugger, chip: SimChip) -> None:
    run_until_ready(debugger, chip)
    assert debugger.read_variable("s_callback")["value"].endswith("(demo_step)")
    assert debugger.read_variable("s_head")["value"]["next"].endswith("(s_tail)")
    assert debugger.read_variable("s_current->mode")["value"] == "DEMO_MODE_RUN (1)"


def test_string_near_the_end_of_memory(debugger: Debugger, chip: SimChip) -> None:
    """メモリの終わりの近くにある文字列でも、はみ出して読もうとして失敗しません。"""
    run_until_ready(debugger, chip)
    chip.poke(0x2000_FFF9, b"end\0")
    debugger.halt()
    debugger.write_memory("s_status.label", [0x2000_FFF9], 4)
    assert debugger.read_variable("s_status.label")["value"] == '0x2000fff9 ("end")'
    debugger.write_memory("s_status.label", [0x9000_0000], 4)
    assert debugger.read_variable("s_status.label")["value"] == "0x90000000 (読めない番地)"


def test_read_memory(debugger: Debugger, chip: SimChip) -> None:
    run_until_ready(debugger, chip)
    result = debugger.read_memory("g_message", 20, 1)
    assert result["name"] == "g_message"
    assert result["rows"][0].endswith("68 65 6c 6c 6f 00 00 00 00 00 00 00 00 00 00 00  |hello...........|")
    assert len(result["rows"]) == 2
    vectors = debugger.read_memory("0x0", 2, 4)
    assert vectors["rows"][0].startswith("0x00000000: 20010000 ")
    assert debugger.read_memory("main", 1, 2)["name"] == "main"
    offset = debugger.read_memory("g_message+4", 1, 1)
    assert offset["rows"][0].endswith("|o|")


@pytest.mark.parametrize(("location", "count", "width", "message"), [
    ("0x20000000", 2000, 4, "4096 バイトまで"),
    ("0x20000001", 1, 4, "倍数ではない"),
    ("0x90000000", 1, 4, "0x90000000 でバスのエラー"),
    ("nothing", 1, 4, "変数がありません"),
])
def test_read_memory_errors(debugger: Debugger, location: str, count: int, width: Any, message: str) -> None:
    with pytest.raises(McuLinkError, match=message):
        debugger.read_memory(location, count, width)


def test_read_registers(debugger: Debugger) -> None:
    with pytest.raises(McuLinkError, match="先に halt"):
        debugger.read_registers()
    stop_at(debugger, "SysTick_Handler")
    result = debugger.read_registers()
    assert result["pc"].endswith("）") and "SysTick_Handler" in result["pc"]
    assert "SysTick" in result["xpsr"]
    assert result["msp"] == result["sp"]


def test_backtrace_with_locals(debugger: Debugger) -> None:
    stop_at(debugger, f"demo.c:{line_of('DEMO_SCALE_RETURN')}")
    result = debugger.backtrace(include_locals=True)
    frames = result["frames"]
    assert "stopped_because" not in result
    assert [frame["function"] for frame in frames] == ["demo_scale", "demo_step", "main"]
    assert frames[0]["locals"] == {"raw": -40, "gain": 10, "scaled": -400}
    assert frames[1]["source"] == f"demo.c:{line_of('DEMO_CALL_SCALE')}"
    assert set(frames[2]["locals"]) == {"last", "now"}


def test_backtrace_through_an_interrupt(debugger: Debugger) -> None:
    stop_at(debugger, "SysTick_Handler")
    frames = debugger.backtrace()["frames"]
    assert frames[0]["function"] == "SysTick_Handler"
    assert frames[1]["interrupted_by"] == "SysTick"
    assert frames[-1]["function"] == "main"


def test_backtrace_needs_a_halted_core(debugger: Debugger) -> None:
    with pytest.raises(McuLinkError, match="先に halt"):
        debugger.backtrace()


# -----------------------------------------------------------------------------
# フォールト
# -----------------------------------------------------------------------------

def test_no_fault(debugger: Debugger) -> None:
    assert debugger.diagnose_fault()["summary"] == "フォールトの印はありません。"


def test_diagnose_fault(debugger: Debugger, chip: SimChip) -> None:
    """HardFault の原因の行、命令、引数、触った番地まで分かります。"""
    crash(debugger, chip)
    result = debugger.diagnose_fault()
    line = line_of("DEMO_BAD_READ")
    assert result["summary"] == f"HardFault が起きました。原因の場所は demo_read_word（demo.c:{line}）です。"
    assert result["address"] == "0xccccccc0"
    assert result["causes"][0].startswith("PRECISERR")
    assert result["origin"]["instruction"].startswith("ldr r")
    assert result["origin"]["locals"] == {"address": "0xccccccc0"}
    frames = debugger.backtrace()["frames"]
    assert [frame["function"] for frame in frames] == ["HardFault_Handler", "demo_read_word", "demo_step", "main"]
    assert frames[2]["source"] == f"demo.c:{line_of('DEMO_CALL_BAD_READ')}"


def test_fault_while_running(debugger: Debugger, chip: SimChip) -> None:
    crash(debugger, chip)
    debugger.remove_stop()
    debugger.resume()
    result = debugger.diagnose_fault()
    assert "halt してから" in result["summary"]
    assert "origin" not in result


def test_lockup(debugger: Debugger, chip: SimChip) -> None:
    """フォールトの処理の中でまたフォールトが起きて、先に進めなくなったコアを調べます。"""
    crash(debugger, chip)
    debugger.remove_stop()
    chip.poke(debugger.firmware().resolve_code("HardFault_Handler")[0], b"\xff\xde")  # わざと変な命令にします
    debugger.resume()
    assert debugger.wait_for_halt(5)
    assert debugger.core_state()["state"] == "lockup"
    debugger.halt()
    assert "ロックアップ" in debugger.core_state()["note"]
    assert debugger.diagnose_fault()["origin"]["function"] == "demo_read_word"


def test_old_fault_marks(debugger: Debugger, chip: SimChip) -> None:
    """フォールトの処理の中でないときの印は、前に起きたものです。いまの場所を原因とは言いません。"""
    run_until_ready(debugger, chip)
    chip.registers[0xE000ED28] = 1 << 25
    debugger.halt()
    result = debugger.diagnose_fault()
    assert result["causes"][0].startswith("DIVBYZERO")
    assert "前に起きたもの" in result["summary"]
    assert "origin" not in result


# -----------------------------------------------------------------------------
# 周辺レジスタ
# -----------------------------------------------------------------------------

def test_list_peripherals(debugger: Debugger) -> None:
    assert debugger.list_peripherals()["total"] == 2
    assert debugger.list_peripherals("can")["peripherals"] == [f"CAN0（0x{CAN0:08x}）"]
    listed = debugger.read_peripheral("can0")["registers"]
    assert any(item.startswith("ESR1［読むと変わる］") for item in listed)
    assert any(item.startswith("MB0_CS〜MB3_CS（4 個）") for item in listed)


def test_read_peripheral(debugger: Debugger, chip: SimChip) -> None:
    chip.registers[CAN0 + 0x1C] = 0x0000_0080
    result = debugger.read_peripheral("CAN0", ["ecr", "MB1_*"])
    assert result["registers"]["ECR"] == {
        "address": "0x400d401c", "value": "0x00000080", "fields": {"TXERRCNT": 128, "RXERRCNT": 0},
    }
    assert set(result["registers"]) == {"ECR", "MB1_CS", "MB1_ID"}


def test_registers_that_change_when_read(debugger: Debugger, chip: SimChip) -> None:
    """読むと印が消えるレジスタは、はっきり頼まれるまで読みません。"""
    chip.registers[CAN0_ESR1] = 1 << 13 | 1 << 4
    skipped = debugger.read_peripheral("CAN0", ["ESR1"])
    assert "allow_side_effects" in skipped["skipped"][0]
    with pytest.raises(McuLinkError, match="CAN0 の ESR1"):
        debugger.read_memory(hex(CAN0), 16, 4)
    debugger.write_memory("s_current", [CAN0_ESR1], 4)
    with pytest.raises(McuLinkError, match="CAN0 の ESR1"):
        debugger.read_variable("s_current->count")
    assert chip.registers[CAN0_ESR1] >> 13 & 1

    result = debugger.read_peripheral("CAN0", ["ESR1"], allow_side_effects=True)
    assert result["registers"]["ESR1"]["fields"] == {"FLTCONF": "1 (error_passive)", "ACKERR": 1}
    assert not chip.registers[CAN0_ESR1] >> 13 & 1


def test_secure_alias_is_also_guarded(debugger: Debugger) -> None:
    """TrustZone のあるチップでは、同じ回路が 0x5… の番地にも見えます。"""
    debugger.connect()
    device = debugger._svd_device()
    assert side_effect_register(device, 0x500D_4020, 4) == "CAN0 の ESR1"
    assert side_effect_register(device, 0x400D_401C, 4) is None


def test_peripheral_errors(debugger: Debugger) -> None:
    with pytest.raises(McuLinkError, match="似た名前：CAN0"):
        debugger.read_peripheral("CAN1")
    with pytest.raises(McuLinkError, match="NOPE はありません"):
        debugger.read_peripheral("CAN0", ["NOPE"])
    assert "書くだけ" in debugger.read_peripheral("LPUART4", ["TCBR*"])["skipped"][0]


# -----------------------------------------------------------------------------
# ELF とフラッシュの食い違い
# -----------------------------------------------------------------------------

def other_elf(elf: Path) -> Path:
    """もう片方のコンパイラでビルドした ELF です（中身の違うファームウェアとして使います）。"""
    return FIXTURES / ("demo-clang.elf" if "gcc" in elf.name else "demo-gcc.elf")


def test_warning_when_flash_differs(debugger: Debugger, chip: SimChip, elf: Path) -> None:
    chip.load(Firmware(other_elf(elf)).segments)
    assert debugger.firmware_warning() is None  # つなぐまでは比べられません
    debugger.connect()
    warning = debugger.firmware_warning()
    assert warning is not None and "違います" in warning
    assert debugger.status()["firmware"]["matches_flash"] is False


def test_rebuilt_elf_is_read_again(make_debugger: MakeDebugger, elf: Path, tmp_path: Path) -> None:
    """ビルドし直した ELF は、サーバーを起動し直さなくても読み直します。書き込むまでは警告が出ます。"""
    path = tmp_path / "firmware.elf"
    shutil.copy(elf, path)
    debugger = make_debugger(elf=path)
    debugger.connect()
    assert debugger.firmware_warning() is None
    shutil.copy(other_elf(elf), path)
    os.utime(path, (1, 1))
    assert debugger.firmware_warning() is not None
    path.unlink()
    with pytest.raises(McuLinkError, match="先にファームウェアをビルド"):
        debugger.firmware()


def test_works_without_elf(make_debugger: MakeDebugger) -> None:
    """ELF がなくても、番地を使う操作はできます。"""
    debugger = make_debugger(elf=None)
    assert "名前は使えません" in debugger.status()["firmware"]["note"]
    with pytest.raises(McuLinkError, match="--elf"):
        debugger.read_variable("s_status")
    debugger.halt()
    assert "function" not in debugger.core_state()
    assert debugger.set_breakpoint("0x404")["address"] == "0x00000404"
    assert debugger.diagnose_fault()["causes"] == []
    assert debugger.firmware_warning() is None


# -----------------------------------------------------------------------------
# 書く
# -----------------------------------------------------------------------------

def test_write_memory(debugger: Debugger, chip: SimChip) -> None:
    run_until_ready(debugger, chip)
    result = debugger.write_memory("s_status.temperature_raw", [-1], 2)
    assert (result["before"], result["after"]) == (["0xffd8"], ["0xffff"])
    assert debugger.read_variable("s_status.temperature_raw")["value"] == -1
    result = debugger.write_memory("g_message", list(b"bye\0"), 1)
    assert debugger.read_variable("g_message")["value"] == "bye"


@pytest.mark.parametrize(("location", "values", "width", "message"), [
    ("0x100", [1], 4, "RAM の中ではありません"),  # フラッシュ
    (hex(CAN0), [1], 4, "RAM の中ではありません"),  # 周辺レジスタ
    ("0x2000fffc", [1, 2], 4, "RAM の中ではありません"),  # RAM の終わりをまたぐ
    ("0x20000002", [1], 4, "倍数ではない"),
    ("0x20000000", [256], 1, "256 は 1 バイトに入りません"),
])
def test_write_memory_refuses(
    debugger: Debugger, location: str, values: list[int], width: Any, message: str,
) -> None:
    with pytest.raises(McuLinkError, match=message):
        debugger.write_memory(location, values, width)


def test_flash(debugger: Debugger, chip: SimChip, elf: Path, firmware: Firmware) -> None:
    """違うファームウェアが入ったチップに書き込み、照合して、動かします。ほかの場所は消しません。"""
    chip.load(Firmware(other_elf(elf)).segments)
    chip.poke(0x3_0000, b"keep")
    debugger.connect()
    assert debugger.firmware_warning() is not None

    result = debugger.flash()
    assert result["verified"] is True
    assert result["bytes"] == sum(len(data) for _, data in firmware.segments)
    for address, data in firmware.segments:
        assert chip.peek(address, len(data)) == data
    assert chip.flash_erases == [0]
    assert chip.peek(0x3_0000, 4) == b"keep"

    assert debugger.connected  # 書く前につないでいたので、つなぎ直しています
    assert debugger.core_state() == {"state": "running"}
    assert debugger.firmware_warning() is None
    run_until_ready(debugger, chip)


def test_flash_without_connecting_first(debugger: Debugger, chip: SimChip) -> None:
    debugger.flash()
    assert not debugger.connected
    assert not chip.halted


def move_first_segment(elf: Path, tmp_path: Path, address: int) -> Path:
    """最初のセグメントを書き込む番地（p_paddr）を変えた ELF を作ります。"""
    data = bytearray(elf.read_bytes())
    table, = struct.unpack_from("<I", data, 28)
    struct.pack_into("<I", data, table + 12, address)
    path = tmp_path / "moved.elf"
    path.write_bytes(data)
    return path


@pytest.mark.parametrize("address", [0x1000_0000, 0x2000_0000, 0x3_FFF0])
def test_flash_refuses_places_outside_flash(
    debugger: Debugger, chip: SimChip, elf: Path, tmp_path: Path, address: int,
) -> None:
    """pyOCD は、フラッシュの外のデータを警告だけで読み飛ばします。書く前に気づいて、何も消さずにやめます。"""
    debugger.connect()
    with pytest.raises(McuLinkError, match="フラッシュは変えていません"):
        debugger.flash(move_first_segment(elf, tmp_path, address))
    assert chip.flash_erases == []


def test_flash_protects_the_boot_settings(debugger: Debugger, elf: Path, tmp_path: Path) -> None:
    """MCX N の起動とデバッグの設定（IFR）は、pack にフラッシュとして載っていても、書き込みません。"""
    session: Any = SimpleNamespace(board=SimpleNamespace(target_type="mcxn947vdf"))
    for address in (0x0100_4000, 0x1100_4000):
        firmware = Firmware(move_first_segment(elf, tmp_path, address))
        with pytest.raises(McuLinkError, match="CFPA・CMPA"):
            debugger._check_flashable(session, firmware)


def test_flash_that_does_not_stick(
    debugger: Debugger, chip: SimChip, elf: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pyOCD は、書いたあとの照合をしません。書けていなければ、失敗と報告することを確かめます。"""
    chip.load(Firmware(other_elf(elf)).segments)
    real = chip._flash_command
    monkeypatch.setattr(chip, "_flash_command", lambda command: real(command) if command != 2 else None)
    with pytest.raises(McuLinkError, match="照合が合いません"):
        debugger.flash()


def test_flash_needs_an_elf(make_debugger: MakeDebugger, tmp_path: Path) -> None:
    with pytest.raises(McuLinkError, match="--elf"):
        make_debugger(elf=None).flash()
    with pytest.raises(McuLinkError, match="ビルドしてください"):
        make_debugger().flash(tmp_path / "none.elf")
