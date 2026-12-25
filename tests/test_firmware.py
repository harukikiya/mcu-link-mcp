"""firmware.py のテストです。ELF から、名前・番地・行番号・型を正しく取り出せることを確かめます。"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from mcu_link_mcp.errors import McuLinkError
from mcu_link_mcp.firmware import Firmware, Row

from .conftest import FIXTURES, line_of
from .sim.chip import SimChip


def no_read(_address: int, _size: int) -> bytes:
    """ポインタをたどらない式では、チップを読まないことを確かめるための関数です。"""
    raise AssertionError("チップを読む必要はないはずです")


# -----------------------------------------------------------------------------
# ELF を開く
# -----------------------------------------------------------------------------

def test_missing_elf(tmp_path: Path) -> None:
    with pytest.raises(McuLinkError, match="ビルドしてください"):
        Firmware(tmp_path / "none.elf")


def test_not_an_elf(tmp_path: Path) -> None:
    path = tmp_path / "text.elf"
    path.write_text("これは ELF ではありません", encoding="utf-8")
    with pytest.raises(McuLinkError, match="ELF ではありません"):
        Firmware(path)


def test_file_can_be_replaced_after_loading(tmp_path: Path) -> None:
    """読み込んだあとでファイルが書き換わっても（ビルドし直しなど）、読み込んだ内容は変わりません。"""
    path = tmp_path / "demo.elf"
    shutil.copy(FIXTURES / "demo-gcc.elf", path)
    firmware = Firmware(path)
    path.write_bytes(b"")
    assert firmware.rows


# -----------------------------------------------------------------------------
# 名前と行番号
# -----------------------------------------------------------------------------

def test_describe_address(firmware: Firmware) -> None:
    start = next(item for item in firmware.functions if item.name == "demo_scale")
    place = firmware.describe(start.address + 2)
    assert place["function"] == "demo_scale+0x2"
    assert place["source"].startswith("demo.c:")


def test_address_outside_functions(firmware: Firmware) -> None:
    assert firmware.function_at(0x3FF00) is None
    assert firmware.describe(0x3FF00) == {"address": "0x0003ff00"}


def test_name_of_variable(firmware: Firmware) -> None:
    address, _ = firmware.resolve_data("s_ring", no_read)
    assert firmware.name_of(address) == "s_ring"
    assert firmware.name_of(address + 5) == "s_ring+0x5"


def test_search_finds_functions_and_variables(firmware: Firmware) -> None:
    found, total = firmware.search("demo_s", 10)
    assert total == len(found) == 2
    assert {item["name"] for item in found} == {"demo_scale", "demo_step"}
    assert all("function" not in item for item in found)

    found, total = firmware.search("STATUS", 10)
    assert [(item["name"], item["kind"], item["type"]) for item in found] == [("s_status", "variable", "demo_status_t")]
    assert found[0]["defined_in"] == "demo.c"


def test_search_puts_the_exact_name_first(firmware: Firmware) -> None:
    found, total = firmware.search("main", 1)
    assert found[0]["name"] == "main"
    assert total >= 1


# -----------------------------------------------------------------------------
# ブレークポイントを置く場所
# -----------------------------------------------------------------------------

def test_function_breakpoint_is_after_the_prologue(firmware: Firmware) -> None:
    function = next(item for item in firmware.functions if item.name == "demo_scale")
    address, = firmware.resolve_code("demo_scale")
    assert function.address < address < function.address + function.size
    row = firmware.row_at(address)
    assert row is not None and row.line == line_of("DEMO_SCALE_RETURN") - 1


def test_assembly_function_has_no_prologue(firmware: Firmware) -> None:
    """アセンブリの関数（スタートアップの割り込みの関数など）では、先頭の命令で止めます。"""
    start = next(item.address for item in firmware.functions if item.name == "HardFault_Handler")
    firmware.rows = [Row(start, start + 2, "startup.S", 1, True), Row(start + 2, start + 4, "startup.S", 2, True)]
    assert firmware.resolve_code("HardFault_Handler") == [start]


@pytest.mark.parametrize("file", ["demo.c", "./demo.c"])
def test_file_and_line(firmware: Firmware, file: str) -> None:
    line = line_of("DEMO_COUNT_UP")
    address, = firmware.resolve_code(f"{file}:{line}")
    assert firmware.describe(address)["source"] == f"demo.c:{line}"
    assert firmware.function_at(address).name == "demo_step"  # type: ignore[union-attr]


def test_line_without_code_moves_to_the_next_line(firmware: Firmware) -> None:
    """空行やコメントの行を指定されたら、次にコードのある行にします。"""
    line = line_of("DEMO_CALL_SCALE")
    address, = firmware.resolve_code(f"demo.c:{line + 1}")
    assert firmware.describe(address)["source"] == f"demo.c:{line + 2}"


def test_first_line_of_a_function_means_its_body(firmware: Firmware) -> None:
    """関数の始まりの行を指定されたら、引数が読めるように、準備が終わった場所にします。"""
    first_line = line_of("DEMO_SCALE_RETURN") - 3
    assert firmware.resolve_code(f"demo.c:{first_line}") == firmware.resolve_code("demo_scale")


def test_folder_can_be_given(firmware: Firmware) -> None:
    line = line_of("CHECKSUM_ADD", "lib/checksum.c")
    address, = firmware.resolve_code(f"lib/checksum.c:{line}")
    assert firmware.function_at(address).name == "checksum_add"  # type: ignore[union-attr]
    with pytest.raises(McuLinkError, match="ありません"):
        firmware.resolve_code(f"other/checksum.c:{line}")


def test_discarded_function_is_not_found(firmware: Firmware) -> None:
    """リンカが捨てた関数の情報は、番地 0 のまま ELF に残ります。そこに置いてはいけません。"""
    with pytest.raises(McuLinkError, match="関数がありません"):
        firmware.resolve_code("demo_unused")
    line = line_of("DEMO_UNUSED_LINE")
    addresses = firmware.resolve_code(f"demo.c:{line}")
    assert all(firmware.function_at(address).name == "demo_scale" for address in addresses)  # type: ignore[union-attr]
    assert all(row.start >= 0x400 for row in firmware.rows)


def test_discarded_variable_is_not_found(firmware: Firmware) -> None:
    """捨てた変数の情報も、番地 0 のまま残ります。フラッシュの先頭を、変数の値として読んではいけません。"""
    with pytest.raises(McuLinkError, match="変数がありません"):
        firmware.resolve_data("s_unused", no_read)


def test_unknown_places(firmware: Firmware) -> None:
    with pytest.raises(McuLinkError, match="似た名前：demo_scale"):
        firmware.resolve_code("scale")
    with pytest.raises(McuLinkError, match="find_symbol"):
        firmware.resolve_code("nothing_like_this")
    with pytest.raises(McuLinkError, match="ファイル名"):
        firmware.resolve_code("nothing.c:10")
    with pytest.raises(McuLinkError, match="コードがありません"):
        firmware.resolve_code("demo.c:9999")


def test_number_is_an_address(firmware: Firmware) -> None:
    assert firmware.resolve_code("0x405") == [0x404]


def test_same_file_name_in_two_folders(firmware: Firmware) -> None:
    firmware.rows = [Row(0x400, 0x402, "a/main.c", 1, True), Row(0x402, 0x404, "b/main.c", 1, True)]
    with pytest.raises(McuLinkError, match="a/main.c, b/main.c"):
        firmware.resolve_code("main.c:1")
    assert firmware.resolve_code("b/main.c:1") == [0x402]


# -----------------------------------------------------------------------------
# 変数
# -----------------------------------------------------------------------------

@pytest.mark.parametrize(("expression", "type_name", "size"), [
    ("s_status", "demo_status_t", None),
    ("s_status.temperature_raw", "int16_t", 2),
    ("s_ring[3]", "uint8_t", 1),
    ("s_matrix[1]", "int32_t[3]", 12),
    ("s_word.bytes[2]", "uint8_t", 1),
    ("demo_step::calls", "uint32_t", 4),
    ("demo.c::s_ticks", "uint32_t", 4),
    ("g_message", "char[16]", 16),
])
def test_variable_expression(firmware: Firmware, expression: str, type_name: str, size: int | None) -> None:
    _, ctype = firmware.resolve_data(expression, no_read)
    assert ctype.name.replace("volatile ", "") == type_name
    assert size is None or ctype.size == size


def test_member_and_element_addresses(firmware: Firmware) -> None:
    ring, _ = firmware.resolve_data("s_ring", no_read)
    assert firmware.resolve_data("s_ring[7]", no_read)[0] == ring + 7
    matrix, _ = firmware.resolve_data("s_matrix", no_read)
    assert firmware.resolve_data("s_matrix[1][2]", no_read)[0] == matrix + 4 * 5


def test_pointers_are_followed(firmware: Firmware, chip: SimChip) -> None:
    chip.run(3000)  # 変数の初期値を RAM に写し終わるまで進めます
    status, _ = firmware.resolve_data("s_status", no_read)
    assert firmware.resolve_data("s_current->count", chip.peek)[0] == status
    tail, _ = firmware.resolve_data("s_tail", no_read)
    assert firmware.resolve_data("s_head.next->value", chip.peek)[0] == tail
    with pytest.raises(McuLinkError, match="NULL"):
        firmware.resolve_data("s_tail.next->value", chip.peek)


def test_same_name_in_two_files(firmware: Firmware) -> None:
    """同じ名前の static 変数が 2 つあるときは、選べる書き方を知らせます。"""
    with pytest.raises(McuLinkError, match=r"複数あります：.*demo\.c::s_total.*") as caught:
        firmware.resolve_data("s_total", no_read)
    assert "lib/checksum.c::s_total" in str(caught.value)
    first, _ = firmware.resolve_data("demo.c::s_total", no_read)
    second, _ = firmware.resolve_data("lib/checksum.c::s_total", no_read)
    assert first != second
    assert firmware.resolve_data("checksum.c::s_total", no_read)[0] == second


@pytest.mark.parametrize(("expression", "message"), [
    ("s_statu", "似た名前：s_status"),
    ("nothing", "find_symbol"),
    ("s_status.nope", "あるもの：count、temperature_raw"),
    ("s_current.mode", "-> を使ってください"),
    ("s_status->mode", "ポインタではありません"),
    ("s_ring[100]", "範囲の外"),
    ("s_ticks[0]", "配列ではありません"),
    ("s_status.flags.level", "ビットフィールド"),
    ("s_ring[i]", "書き方が分かりません"),
])
def test_wrong_expressions_explain_themselves(firmware: Firmware, expression: str, message: str) -> None:
    with pytest.raises(McuLinkError, match=message):
        firmware.resolve_data(expression, no_read)


def test_self_referencing_struct(firmware: Firmware) -> None:
    """自分自身を指すポインタのある構造体でも、型を調べるのが終わります。"""
    _, ctype = firmware.resolve_data("s_head", no_read)
    pointer = ctype.member("next")
    assert pointer is not None and pointer.type.target is not None
    assert pointer.type.target().name == "demo_node_t" or pointer.type.target().name == "struct demo_node"
