"""unwind.py のテストです。スタックの中身を手で作って、割り込みをまたぐたどり方を確かめます。

ふつうの関数の呼び出しをたどることは、動いているチップで test_debugger.py が確かめます。ここでは、
シミュレートしたチップでは起こせない形（RTOS のタスクのスタック、小数の計算の途中、TrustZone）を扱います。
"""
from __future__ import annotations

import struct

import pytest

from mcu_link_mcp.errors import McuLinkError
from mcu_link_mcp.firmware import Firmware
from mcu_link_mcp.unwind import LR, PC, SP, exception_name, is_exception_return, unwind

MAIN_STACK = 0x2000_8000
TASK_STACK = 0x2000_4000


class Stack:
    """読み取り専用の、小さなメモリです。書いていない番地を読むと失敗します。"""

    def __init__(self) -> None:
        self.bytes: dict[int, int] = {}

    def put(self, address: int, *words: int) -> None:
        for index, byte in enumerate(struct.pack(f"<{len(words)}I", *words)):
            self.bytes[address + index] = byte

    def read(self, address: int, size: int) -> bytes:
        try:
            return bytes(self.bytes[address + index] for index in range(size))
        except KeyError:
            raise McuLinkError("読めません") from None


def address_of(firmware: Firmware, name: str) -> int:
    return next(item.address for item in firmware.functions if item.name == name)


def in_handler(firmware: Firmware, link: int) -> dict[int, int]:
    """HardFault_Handler の先頭で止まったときのレジスタです。"""
    return {**dict.fromkeys(range(13), 0), SP: MAIN_STACK, LR: link, PC: address_of(firmware, "HardFault_Handler")}


@pytest.mark.parametrize(("link", "stack", "size"), [
    (0xFFFF_FFF9, MAIN_STACK, 32),  # 割り込みの外で、メインのスタックを使っていた
    (0xFFFF_FFFD, TASK_STACK, 32),  # RTOS のタスクのスタック（PSP）を使っていた
    (0xFFFF_FFED, TASK_STACK, 104),  # 小数の計算の途中だった（S0〜S15 なども積まれる）
    (0xFFFF_FFBC, TASK_STACK, 32),  # TrustZone のないコアか、Non-secure だけで動いていた
])
def test_interrupted_place(firmware: Firmware, link: int, stack: int, size: int) -> None:
    """EXC_RETURN の印に合わせて、正しいスタックの、正しい位置から読みます。"""
    memory = Stack()
    broken = address_of(firmware, "main") + 8
    memory.put(stack, 0xA0, 0xA1, 0xA2, 0xA3, 0xAC, 0x1234_5679, broken, 0x0100_0000)
    frames, reason = unwind(firmware, in_handler(firmware, link), 3, TASK_STACK, memory.read)
    assert reason is None
    assert [frame.pc for frame in frames] == [address_of(firmware, "HardFault_Handler"), broken]
    place = frames[1]
    assert place.interrupted_by == 3
    assert (place.registers[0], place.registers[12], place.registers[LR]) == (0xA0, 0xAC, 0x1234_5679)
    assert place.registers[SP] == stack + size


@pytest.mark.parametrize("link", [0xFFFF_FFF8, 0xFFFF_FFBD, 0xFFFF_FFD9])
def test_security_boundary_is_not_guessed(firmware: Firmware, link: int) -> None:
    """TrustZone をまたぐ割り込みは、積み方が違うので、間違った場所を見せずにやめます。"""
    frames, reason = unwind(firmware, in_handler(firmware, link), 3, TASK_STACK, Stack().read)
    assert len(frames) == 1
    assert reason is not None and "TrustZone" in reason


def test_alignment_padding(firmware: Firmware) -> None:
    """積まれた xPSR のビット 9 は、スタックをそろえるために 4 バイトずらした印です。"""
    memory = Stack()
    memory.put(MAIN_STACK, 0, 0, 0, 0, 0, 0, address_of(firmware, "main") + 8, 0x0100_0200)
    frames, _ = unwind(firmware, in_handler(firmware, 0xFFFF_FFF9), 3, 0, memory.read)
    assert frames[1].registers[SP] == MAIN_STACK + 36


def test_unreadable_stack(firmware: Firmware) -> None:
    """スタックがあふれて読めないときも、分かったところまでを返します。"""
    frames, reason = unwind(firmware, in_handler(firmware, 0xFFFF_FFF9), 3, 0, Stack().read)
    assert len(frames) == 1
    assert reason is not None and "スタックを読めませんでした" in reason


def test_return_address_outside_the_elf(firmware: Firmware) -> None:
    frames, reason = unwind(firmware, in_handler(firmware, 0x1300_1235), 0, 0, Stack().read)
    assert len(frames) == 1
    assert reason is not None and "0x13001235" in reason


def test_exception_return_values() -> None:
    assert is_exception_return(0xFFFF_FFF9) and is_exception_return(0xFFFF_FFBC)
    # リセットした直後の LR と、ふつうの番地は、違います。
    assert not is_exception_return(0xFFFF_FFFF) and not is_exception_return(0x0000_0473)


def test_exception_names() -> None:
    assert exception_name(3) == "HardFault"
    assert exception_name(16 + 62, {62: "CAN0"}) == "CAN0（IRQ 62）"
    assert exception_name(16 + 5) == "IRQ 5"
