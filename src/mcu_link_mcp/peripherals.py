"""周辺回路のレジスタを、名前で探して読み解くモジュールです。

SVD とは
--------
チップの周辺回路のレジスタの、名前・番地・ビットの意味をまとめたファイルです（CMSIS-Pack に入っています）。
これがあると、``0x400D401C`` の値ではなく「CAN0 の ECR の TXERRCNT は 128」と読めます。

読むだけで中身が変わるレジスタ
------------------------------
読んだだけで印が消えたり、受信したデータが 1 つ減ったりするレジスタがあります。たとえば MCXN947 の
CAN の ESR1 は、読むとエラーの印が消えます。デバッガが読むと、プログラムがその印を見られなくなるので、
SVD に「読むと変わる」とあるレジスタは、はっきり頼まれたときだけ読みます。

このモジュールは MCP に依存しません。
"""
from __future__ import annotations

import difflib
import fnmatch
import re
from collections.abc import Callable
from typing import Any

from mcu_link_mcp.errors import McuLinkError

#: 一度に読むレジスタの数の上限です。
MAX_REGISTERS: int = 40

#: 周辺回路 1 つのレジスタが並ぶ範囲（バイト）です。大きめに見ています。
_PERIPHERAL_SPAN: int = 0x1_0000

#: 番号の付いたレジスタ（``MB0_CS``・``MB1_CS``…、``TCBR[0]``…）を、1 つにまとめて見せるときの目印です。
_NUMBER = re.compile(r"\d+")


def list_peripherals(device: Any, text: str | None) -> dict[str, Any]:
    """周辺回路の一覧を返します。

    Args:
        device: pyOCD が SVD から作ったチップの情報です。
        text: 名前か説明に含まれる文字です（省略すると全部）。
    """
    wanted: str = (text or "").lower()
    found: list[str] = [
        f"{peripheral.name}（0x{peripheral.base_address:08x}）"
        for peripheral in device.peripherals
        if wanted in peripheral.name.lower() or wanted in (peripheral.description or "").lower()
    ]
    return {"total": len(found), "peripherals": found}


def find_peripheral(device: Any, name: str) -> Any:
    """周辺回路を名前で探します（大文字と小文字は区別しません）。"""
    for peripheral in device.peripherals:
        if peripheral.name.lower() == name.strip().lower():
            return peripheral
    near: list[str] = difflib.get_close_matches(
        name.strip().upper(), [item.name for item in device.peripherals], n=5,
    )
    hint: str = f"似た名前：{', '.join(near)}" if near else "list_peripherals で名前を確かめてください。"
    raise McuLinkError(f"周辺回路がありません：{name}。{hint}")


def list_registers(peripheral: Any) -> dict[str, Any]:
    """レジスタの一覧を返します（値は読みません）。

    番号だけが違うレジスタは、1 つにまとめます。CAN のメッセージバッファのように、何百個もあるためです。
    """
    groups: dict[str, list[Any]] = {}
    for register in peripheral.registers:
        groups.setdefault(_NUMBER.sub("#", register.name), []).append(register)
    registers: list[str] = []
    for members in groups.values():
        first: Any = members[0]
        name: str = first.name if len(members) == 1 else f"{first.name}〜{members[-1].name}（{len(members)} 個）"
        note: str = "［読むと変わる］" if _changes_when_read(first) else ""
        note += "［書くだけ］" if _is_write_only(first) else ""
        registers.append(f"{name}{note}：{_one_line(first.description)}")
    return {"peripheral": peripheral.name, "address": f"0x{peripheral.base_address:08x}",
            "description": _one_line(peripheral.description), "registers": registers}


def read_registers(peripheral: Any, names: list[str], read32: Callable[[int, int], int],
                   allow_side_effects: bool) -> dict[str, Any]:
    """レジスタを読み、ビットの意味に分けて返します。

    Args:
        peripheral: 周辺回路です。
        names: レジスタの名前です。``MB0_*`` のように ``*`` も使えます。
        read32: 番地と大きさ（ビット）を受け取り、値を返す関数です。
        allow_side_effects: 読むと中身が変わるレジスタも読むかです。

    Raises:
        McuLinkError: 名前がないとき、読めないレジスタを頼まれたときです。
    """
    chosen: list[Any] = []
    for name in names:
        matched: list[Any] = [
            register for register in peripheral.registers
            if fnmatch.fnmatchcase(register.name.lower(), _pattern(name))
        ]
        if not matched:
            raise McuLinkError(
                f"{peripheral.name} に {name} はありません。registers を省略して呼ぶと、レジスタの一覧を返します。"
            )
        chosen.extend(register for register in matched if register not in chosen)
    if len(chosen) > MAX_REGISTERS:
        raise McuLinkError(
            f"一度に読めるのは {MAX_REGISTERS} 個までです（当てはまるもの：{len(chosen)} 個）。名前を絞ってください。"
        )

    result: dict[str, Any] = {}
    skipped: list[str] = []
    for register in chosen:
        if _is_write_only(register):
            skipped.append(f"{register.name}：書くだけのレジスタなので、読めません")
        elif _changes_when_read(register) and not allow_side_effects:
            skipped.append(
                f"{register.name}：読むと中身が変わるので、読みませんでした（プログラムの動きが変わることがあります）。"
                "それでも読むなら、allow_side_effects を true にしてください"
            )
        else:
            address: int = peripheral.base_address + register.address_offset
            value: int = read32(address, register.size or 32)
            result[register.name] = _present_register(register, address, value)
    return {"peripheral": peripheral.name, "registers": result, **({"skipped": skipped} if skipped else {})}


def side_effect_register(device: Any, address: int, size: int) -> str | None:
    """番地の範囲に、読むと中身が変わるレジスタがあれば、その名前を返します。

    番地を直に指定して読むときに、うっかり触らないようにするためです。

    Args:
        device: pyOCD が SVD から作ったチップの情報です。
        address: 読む範囲の先頭です。
        size: 読む大きさ（バイト）です。
    """
    # TrustZone のあるチップでは、同じ回路が 0x4…（Non-secure）と 0x5…（Secure）の 2 つの番地に見えます。
    # SVD にあるのは 0x4… のほうなので、そろえて比べます。
    if address >> 28 == 0x5:
        address -= 0x1000_0000
    for peripheral in device.peripherals:
        start: int = peripheral.base_address
        if not start <= address + size - 1 or address >= start + _PERIPHERAL_SPAN:
            continue
        for register in peripheral.registers:
            place: int = start + register.address_offset
            if place < address + size and address < place + (register.size or 32) // 8 and _changes_when_read(register):
                return f"{peripheral.name} の {register.name}"
    return None


def _pattern(name: str) -> str:
    """``TIMEOUT[0]`` の角かっこを、ワイルドカードではなく文字として扱えるようにします。"""
    return re.sub(r"\[", "[[]", name.strip().lower())


def _present_register(register: Any, address: int, value: int) -> dict[str, Any]:
    digits: int = (register.size or 32) // 4
    result: dict[str, Any] = {"address": f"0x{address:08x}", "value": f"0x{value:0{digits}x}"}
    fields: dict[str, Any] = {}
    for item in register.fields or []:
        if item.is_reserved:
            continue
        number: int = value >> item.bit_offset & ((1 << item.bit_width) - 1)
        meaning: str | None = next(
            (option.name for option in item.enumerated_values or [] if option.value == number), None,
        )
        fields[item.name] = f"{number} ({meaning})" if meaning else number
    if fields:
        result["fields"] = fields
    return result


def _changes_when_read(register: Any) -> bool:
    if register.read_action:
        return True
    return any(item.read_action for item in register.fields or [])


def _is_write_only(register: Any) -> bool:
    return (register.access or "").startswith("write-only")


def _one_line(text: str | None) -> str:
    return " ".join((text or "").split())
