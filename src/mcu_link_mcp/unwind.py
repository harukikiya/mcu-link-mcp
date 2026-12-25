"""止まった場所から、呼び出し元を順にたどるモジュールです（バックトレース）。

関数の呼び出しをたどる
----------------------
関数は、始まりで「戻る番地」や使うレジスタをスタックに積みます。どこに何を積んだかは、ELF の中の情報
（:meth:`Firmware.unwind_rule`）で分かるので、積んだ値を読み戻すと、呼び出し元のレジスタの値が求まります。
これを繰り返すと、main までたどれます。

割り込みとフォールトをたどる
----------------------------
Cortex-M は、割り込みやフォールトが起きると、そのときのレジスタ 8 個を**ハードウェアが**スタックに積み、
LR に EXC_RETURN という特別な値（``0xFFFFFF`` で始まる）を入れます。戻る番地がこの値になっていたら、
その関数は呼ばれたのではなく、割り込みで始まったということです。積まれた 8 個を読めば、
割り込まれた場所（フォールトなら、原因の命令）が分かります。

TrustZone の Secure と Non-secure をまたぐ割り込みは、積み方も、使うスタックも変わるので、対応していません
（間違った場所を見せないように、そこでやめて、理由を返します）。

このモジュールは pyOCD にも MCP にも依存しません。
"""
from __future__ import annotations

import struct
from dataclasses import dataclass

from mcu_link_mcp.errors import McuLinkError
from mcu_link_mcp.firmware import Firmware, Function, ReadMemory, UnwindRule

SP, LR, PC = 13, 14, 15

#: たどる段数の上限です。スタックが壊れていても、終わるようにするためです。
MAX_FRAMES: int = 32

#: 番号の小さい例外の名前です（Armv8-M のマニュアルで決まっています）。16 番からは、チップごとの割り込みです。
EXCEPTION_NAMES: dict[int, str] = {
    1: "Reset", 2: "NMI", 3: "HardFault", 4: "MemManage", 5: "BusFault", 6: "UsageFault", 7: "SecureFault",
    11: "SVCall", 12: "DebugMonitor", 14: "PendSV", 15: "SysTick",
}


@dataclass(frozen=True)
class Frame:
    """呼び出しの 1 段です。"""

    #: 止まっている番地です。呼び出し元では、呼び出しから戻ってくる番地になります。
    pc: int
    #: 関数の名前や行番号を調べるときの番地です。呼び出し元では、呼び出しの命令の中を指すように 1 引いてあります
    #: （呼び出しが関数の最後の命令だと、戻る番地は次の関数のものになるためです）。
    lookup: int
    #: この段で分かっているレジスタの値です（番号は 0〜15 が R0〜R12・SP・LR・PC）。
    registers: dict[int, int]
    #: この関数が呼ばれたときのスタックポインタの値（CFA）です。
    cfa: int | None
    #: この場所が割り込みやフォールトで中断されたときの、例外の番号です。
    interrupted_by: int | None = None


def exception_name(number: int, interrupts: dict[int, str] | None = None) -> str:
    """例外の番号を、名前に変えます。

    Args:
        number: IPSR の値です（0 は割り込みの外）。
        interrupts: チップの割り込みの番号と名前の対応です（SVD から取り出したもの）。
    """
    if number < 16:
        return EXCEPTION_NAMES.get(number, f"例外 {number}")
    name: str | None = (interrupts or {}).get(number - 16)
    return f"{name}（IRQ {number - 16}）" if name else f"IRQ {number - 16}"


def is_exception_return(value: int) -> bool:
    """戻る番地が、割り込みから戻る印（EXC_RETURN）かを返します。

    リセットした直後の LR（0xFFFFFFFF）は、下から 2 番目のビットが 1 なので、EXC_RETURN ではありません。
    """
    return value >= 0xFFFFFF80 and not value & 2


def _crosses_security(value: int) -> bool:
    """EXC_RETURN が、TrustZone の Secure と Non-secure をまたいだ割り込みのものかを返します。

    ビット 6 が割り込まれた側、ビット 0 が割り込みを処理した側です（1 が Secure）。ビット 5 が 0 なのは、
    途中で Non-secure の割り込みを続けて処理したときです。
    """
    secure_stack, default_stacking, secure_handler = bool(value & 0x40), bool(value & 0x20), bool(value & 1)
    return secure_stack != secure_handler or (secure_stack and not default_stacking)


def unwind(
    firmware: Firmware, registers: dict[int, int], xpsr: int, psp: int, read: ReadMemory,
) -> tuple[list[Frame], str | None]:
    """止まった場所から main まで、呼び出しをたどります。

    Args:
        firmware: ELF の情報です。
        registers: 止まっているコアのレジスタ（0〜15）です。
        xpsr: 止まっているコアの xPSR です（下の 9 ビットが、いまの例外の番号）。
        psp: プロセススタックポインタです（RTOS のタスクが使うスタック）。
        read: メモリを読む関数です。

    Returns:
        内側から順に並べた段の一覧と、main より手前で終わったときの理由（main まで届いたら ``None``）です。
    """
    frames: list[Frame] = []
    current: dict[int, int] = dict(registers)
    exact: bool = True  # いまの PC が、止まった命令そのものを指しているか（呼び出し元では False）
    exception: int = xpsr & 0x1FF
    interrupted_by: int | None = None

    while len(frames) < MAX_FRAMES:
        pc: int = current[PC] & ~1
        lookup: int = pc if exact else pc - 1
        rule: UnwindRule | None = firmware.unwind_rule(lookup)
        cfa: int | None = None
        if rule is not None and rule.cfa_register in current:
            cfa = current[rule.cfa_register] + rule.cfa_offset & 0xFFFFFFFF
        frames.append(Frame(pc, lookup, current, cfa, interrupted_by))

        function: Function | None = firmware.function_at(lookup)
        if function is not None and function.name == "main":
            return frames, None

        try:
            caller: dict[int, int] = _caller_registers(current, rule, cfa, read)
        except McuLinkError:
            return frames, "スタックを読めませんでした（スタックポインタが壊れているかもしれません）"
        if cfa is None and not exact:
            return frames, "呼び出し元をたどる情報が ELF にありません"

        back: int = caller.get(LR, 0)
        if is_exception_return(back):
            if _crosses_security(back):
                return frames, "TrustZone の Secure と Non-secure をまたぐ割り込みは、たどれません"
            interrupted_by = exception
            try:
                current, exception = _interrupted_registers(caller, back, psp, read)
            except McuLinkError:
                return frames, "割り込まれた場所のスタックを読めませんでした（スタックのあふれかもしれません）"
            exact = True
            continue
        if back in (0, 0xFFFFFFFF):
            return frames, "これより上の呼び出し元はありません"
        if firmware.function_at((back & ~1) - 1) is None:
            return frames, f"戻る番地 0x{back:08x} が、この ELF の関数の中にありません"
        if not exact and caller[SP] == current[SP] and back & ~1 == pc:
            return frames, "同じ場所を指し続けるので、途中でやめました（スタックが壊れているかもしれません）"
        current = {**caller, PC: back}
        exact, interrupted_by = False, None
    return frames, f"{MAX_FRAMES} 段でやめました（深い再帰か、スタックが壊れています）"


def _caller_registers(
    current: dict[int, int], rule: UnwindRule | None, cfa: int | None, read: ReadMemory,
) -> dict[int, int]:
    """1 段上の関数に戻ったときの、レジスタの値を求めます（PC はまだ入れません）。"""
    # R0〜R3 と R12 は、呼び出された関数が自由に壊してよいので、呼び出し元での値は分かりません。
    caller: dict[int, int] = {number: value for number, value in current.items() if 4 <= number <= 11 or number == LR}
    if rule is None or cfa is None:
        # たどる情報のない関数（アセンブリなど）では、何も積んでいないとみなします。戻る番地は LR にあります。
        caller[SP] = current[SP]
        return caller
    for number, offset in rule.saved.items():
        caller[number] = int.from_bytes(read(cfa + offset & 0xFFFFFFFF, 4), "little")
    caller[SP] = cfa
    return caller


def _interrupted_registers(
    handler: dict[int, int], back: int, psp: int, read: ReadMemory,
) -> tuple[dict[int, int], int]:
    """ハードウェアがスタックに積んだ値から、割り込まれた場所のレジスタを求めます。

    Returns:
        レジスタの値と、割り込まれた場所の例外の番号（割り込みの外なら 0）です。
    """
    stack: int = psp if back & 4 else handler[SP]
    r0, r1, r2, r3, r12, lr, pc, xpsr = struct.unpack("<8I", read(stack, 32))
    size: int = 32 if back & 0x10 else 104  # 小数の計算の途中だと、S0〜S15 なども積まれます
    padding: int = 4 if xpsr & 1 << 9 else 0  # スタックを 8 の倍数にそろえるための詰め物です
    registers: dict[int, int] = {
        **{number: value for number, value in handler.items() if 4 <= number <= 11},
        0: r0, 1: r1, 2: r2, 3: r3, 12: r12, SP: stack + size + padding, LR: lr, PC: pc,
    }
    return registers, xpsr & 0x1FF
