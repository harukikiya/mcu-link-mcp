"""values.py のテストです。バイトの並びが、C の型のとおりの値になることを確かめます。"""
from __future__ import annotations

import struct

import pytest

from mcu_link_mcp.values import MAX_ELEMENTS, CType, Member, decode, decode_member

INT8 = CType("int", "int8_t", 1)
INT16 = CType("int", "int16_t", 2)
UINT8 = CType("uint", "uint8_t", 1)
UINT32 = CType("uint", "uint32_t", 4)
CHAR = CType("char", "char", 1)
MODE = CType("enum", "mode_t", 1, enumerators={0: "IDLE", 1: "RUN", -1: "BROKEN"})


@pytest.mark.parametrize(("ctype", "data", "expected"), [
    (INT16, b"\xd8\xff", -40),
    (UINT32, b"\x44\x33\x22\x11", 0x11223344),
    (CType("bool", "_Bool", 1), b"\x01", True),
    (CType("float", "float", 4), struct.pack("<f", 0.5), 0.5),
    (CType("float", "double", 8), struct.pack("<d", -1.25), -1.25),
    (CHAR, b"A", "65 ('A')"),
    (CHAR, b"\x07", 7),
    (MODE, b"\x01", "RUN (1)"),
    (MODE, b"\x05", "5（名前のない値）"),
    (CType("unknown", "?", 3), b"\x01\x02\x03", "01 02 03"),
])
def test_scalar(ctype: CType, data: bytes, expected: object) -> None:
    assert decode(ctype, data) == expected


def test_negative_enumerator() -> None:
    """負の値を持つ列挙型は、符号なしで読むと 255 になるので、符号付きでも探します。"""
    assert decode(MODE, b"\xff") == "BROKEN (-1)"


@pytest.mark.parametrize(("number", "expected"), [(float("inf"), "inf"), (float("nan"), "nan")])
def test_float_that_json_cannot_hold(number: float, expected: str) -> None:
    assert decode(CType("float", "float", 4), struct.pack("<f", number)) == expected


def test_pointer_shows_what_it_points_to() -> None:
    pointer = CType("pointer", "uint8_t *", 4)
    data = struct.pack("<I", 0x20000004)
    assert decode(pointer, data) == "0x20000004"
    assert decode(pointer, data, lambda _address, _ctype: "s_status") == "0x20000004 (s_status)"
    assert decode(pointer, bytes(4), lambda _address, _ctype: "s_status") == "0x00000000 (NULL)"


def test_char_array_ends_at_zero() -> None:
    text = CType("array", "char[8]", 8, element=CHAR, count=8)
    assert decode(text, b"hello\0xx") == "hello"
    assert decode(text, b"12345678") == "12345678"


def test_long_array_is_cut() -> None:
    count = MAX_ELEMENTS + 10
    ring = CType("array", "uint8_t[74]", count, element=UINT8, count=count)
    result = decode(ring, bytes(range(count)))
    assert result == {"elements": list(range(MAX_ELEMENTS)), "shown": MAX_ELEMENTS, "total": count}


def test_nested_array() -> None:
    row = CType("array", "uint8_t[3]", 3, element=UINT8, count=3)
    matrix = CType("array", "uint8_t[2][3]", 6, element=row, count=2)
    assert decode(matrix, bytes(range(6))) == [[0, 1, 2], [3, 4, 5]]


def test_signed_bit_field() -> None:
    """3 ビットの 0b110 は、符号付きなら -2 です。"""
    member = Member("level", 0, INT8, bit_offset=1, bit_size=3)
    assert decode_member(member, bytes([0b1100])) == -2


def test_anonymous_union_looks_like_part_of_the_struct() -> None:
    inner = CType("struct", "union", 4, members=(Member("word", 0, UINT32), Member("low", 0, UINT8)))
    outer = CType("struct", "struct", 8, members=(Member("id", 0, UINT32), Member("", 4, inner)))
    data = struct.pack("<II", 7, 0x1234)
    assert decode(outer, data) == {"id": 7, "word": 0x1234, "low": 0x34}
    found = outer.member("low")
    assert found is not None and found.offset == 4
