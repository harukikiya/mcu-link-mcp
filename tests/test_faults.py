"""faults.py のテストです。フォールトのレジスタの印が、正しい説明になることを確かめます。"""
from __future__ import annotations

from mcu_link_mcp.faults import explain, summarize


def test_no_marks() -> None:
    result = explain({"CFSR": 0, "HFSR": 0})
    assert result["causes"] == []
    assert "address" not in result


def test_bus_fault_with_address() -> None:
    """PRECISERR（ビット 9）と BFARVALID（ビット 15）が立っているときは、BFAR が失敗した番地です。"""
    result = explain({"CFSR": 0x8200, "HFSR": 0x4000_0000, "MMFAR": 0x1234, "BFAR": 0xCCCC_CCC0})
    assert [cause.split("：")[0] for cause in result["causes"]] == ["PRECISERR", "FORCED"]
    assert result["address"] == "0xccccccc0"


def test_address_without_valid_mark_is_not_shown() -> None:
    """有効の印がないときの BFAR は前の値なので、番地として見せません（値そのものは registers にあります）。"""
    result = explain({"CFSR": 0x0400, "BFAR": 0x1234})
    assert "address" not in result
    assert result["registers"]["BFAR"] == "0x00001234"


def test_memory_protection_and_stack_overflow() -> None:
    result = explain({"CFSR": 1 << 20 | 1 << 7 | 1 << 1, "MMFAR": 0x2000_0000})
    assert [cause.split("：")[0] for cause in result["causes"]] == ["DACCVIOL", "STKOF"]
    assert result["address"] == "0x20000000"


def test_secure_fault() -> None:
    result = explain({"CFSR": 0, "SFSR": 1 << 6 | 1 << 3, "SFAR": 0x3000_0000})
    assert [cause.split("：")[0] for cause in result["causes"]] == ["AUVIOL"]
    assert result["address"] == "0x30000000"


def test_summary_says_how_reliable_the_place_is() -> None:
    """遅れて届くエラーや、スタックに積めなかったときは、分かった場所をそのまま原因とは言いません。"""
    where = "app_run（app.c:10）"
    assert summarize({"CFSR": 1 << 9}, "HardFault", where) == f"HardFault が起きました。原因の場所は {where}です。"
    assert "より少し前の書き込み" in summarize({"CFSR": 1 << 10}, "BusFault", where)
    assert "スタックのあふれ" in summarize({"CFSR": 1 << 12}, "HardFault", where)
