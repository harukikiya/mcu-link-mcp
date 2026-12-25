"""メモリのバイトの並びを、C の型に沿って読み解くモジュールです。

デバッガがチップから読めるのは、ただのバイトの並びです。「この番地は、こういう構造体です」という情報は、
ビルドした ELF の中の DWARF（デバッグ情報の決まった形式）にあります。型の情報を ELF から取り出すのは
firmware.py の役目で、ここでは、取り出した型（:class:`CType`）とバイトの並びから、JSON にできる値を作ります。
"""
from __future__ import annotations

import math
import struct
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

#: 配列の要素を、一度に返す数の上限です。大きなバッファで、AI の読める量を使い切らないようにするためです。
MAX_ELEMENTS: int = 64

#: ポインタの指す先（関数や変数の名前、文字列の中身）を調べる関数です。番地とポインタの型を受け取り、
#: 分からなければ ``None`` を返します。
PointerDescriber = Callable[[int, "CType"], str | None]


def _no_description(_address: int, _ctype: CType) -> None:
    return None


@dataclass(frozen=True)
class Member:
    """構造体や共用体のメンバー 1 つです。"""

    name: str
    #: 構造体の先頭からの位置（バイト）です。
    offset: int
    type: CType
    #: ビットフィールドのときだけ入る、構造体の先頭からの位置（ビット）と幅です。
    bit_offset: int | None = None
    bit_size: int = 0


@dataclass(frozen=True)
class CType:
    """C の型 1 つです。typedef や const・volatile は、外した形で持ちます（名前には残します）。"""

    kind: Literal["int", "uint", "char", "bool", "float", "enum", "pointer", "struct", "array", "unknown"]
    name: str
    size: int
    #: 構造体と共用体のメンバーです。
    members: tuple[Member, ...] = ()
    #: 列挙型の、値と名前の対応です。
    enumerators: Mapping[int, str] = field(default_factory=dict)
    #: 配列の要素の型と数です。
    element: CType | None = None
    count: int = 0
    #: ポインタの指す先の型を返す関数です。自分自身を指す構造体でも終わらなくならないよう、要るときに調べます。
    target: Callable[[], CType] | None = None

    def member(self, name: str) -> Member | None:
        """名前でメンバーを探します。名前のない構造体・共用体の中も探します。"""
        for candidate in self.members:
            if candidate.name == name:
                return candidate
            if not candidate.name:
                inner: Member | None = candidate.type.member(name)
                if inner is not None:
                    offset: int = candidate.offset + inner.offset
                    bit_offset: int | None = inner.bit_offset
                    if bit_offset is not None:
                        bit_offset += 8 * candidate.offset
                    return Member(name, offset, inner.type, bit_offset, inner.bit_size)
        return None


def decode(ctype: CType, data: bytes, describe_pointer: PointerDescriber = _no_description) -> Any:
    """バイトの並びを、型に沿って読み解きます。

    Args:
        ctype: 型です。
        data: 変数の中身です（長さは ``ctype.size`` 以上）。
        describe_pointer: ポインタの指す先を調べる関数です。

    Returns:
        JSON にできる値です。形は型によって変わります。

        - 整数・真偽値・小数：そのままの値（小数の無限大と NaN は文字列）
        - 列挙型：``"DEMO_MODE_RUN (1)"``。名前のない値なら ``"3（名前のない値）"``
        - ポインタ：``"0x20000004 (s_status)"``。文字列を指していれば ``'0x000005f4 ("sensor")'``
        - ``char`` の配列：文字列（終わりの 0 の手前まで）
        - 構造体と共用体：メンバーの名前をキーにした表
        - ほかの配列：値の並び。長いときは、途中までの並びと全体の数
    """
    raw: bytes = data[:ctype.size]
    if ctype.kind == "struct":
        return _decode_struct(ctype, data, describe_pointer)
    if ctype.kind == "array":
        return _decode_array(ctype, data, describe_pointer)
    if ctype.kind == "float":
        return _decode_float(raw)
    if ctype.kind == "unknown":
        return raw.hex(" ")
    number: int = int.from_bytes(raw, "little", signed=ctype.kind == "int")
    return _present_integer(ctype, number, describe_pointer)


def decode_member(member: Member, data: bytes, describe_pointer: PointerDescriber = _no_description) -> Any:
    """構造体のバイトの並びから、メンバー 1 つを読み解きます（ビットフィールドにも対応します）。"""
    if member.bit_offset is None:
        return decode(member.type, data[member.offset:], describe_pointer)
    whole: int = int.from_bytes(data, "little")
    number: int = whole >> member.bit_offset & ((1 << member.bit_size) - 1)
    if member.type.kind == "int" and number >> (member.bit_size - 1):
        number -= 1 << member.bit_size  # 符号付きのビットフィールドは、いちばん上のビットが符号です
    return _present_integer(member.type, number, describe_pointer)


def _present_integer(ctype: CType, number: int, describe_pointer: PointerDescriber) -> Any:
    if ctype.kind == "bool":
        return bool(number)
    if ctype.kind == "enum":
        if ctype.size and number not in ctype.enumerators:
            # 負の値を持つ列挙型かもしれないので、符号付きとしても探します。
            signed: int = number - (1 << 8 * ctype.size)
            number = signed if signed in ctype.enumerators else number
        name: str | None = ctype.enumerators.get(number)
        return f"{name} ({number})" if name else f"{number}（名前のない値）"
    if ctype.kind == "pointer":
        pointed: str | None = describe_pointer(number, ctype) if number else "NULL"
        return f"0x{number:08x} ({pointed})" if pointed else f"0x{number:08x}"
    if ctype.kind == "char":
        return f"{number} ({chr(number)!r})" if 0x20 <= number < 0x7F else number
    return number


def _decode_float(raw: bytes) -> Any:
    formats: dict[int, str] = {2: "<e", 4: "<f", 8: "<d"}
    if len(raw) not in formats:
        return raw.hex(" ")
    number: float = struct.unpack(formats[len(raw)], raw)[0]
    # 無限大と NaN は JSON で書けないので、文字列にします。
    return number if math.isfinite(number) else str(number)


def _decode_struct(ctype: CType, data: bytes, describe_pointer: PointerDescriber) -> dict[str, Any]:
    result: dict[str, Any] = {}
    body: bytes = data[:ctype.size]
    for member in ctype.members:
        value: Any = decode_member(member, body, describe_pointer)
        if member.name:
            result[member.name] = value
        elif isinstance(value, dict):
            result.update(value)  # 名前のない構造体・共用体は、C と同じく、外側のメンバーのように見せます
    return result


def _decode_array(ctype: CType, data: bytes, describe_pointer: PointerDescriber) -> Any:
    element: CType | None = ctype.element
    if element is None or element.size == 0:
        return []
    if element.kind == "char":
        text: bytes = data[:ctype.count]
        end: int = text.find(0)
        return (text if end < 0 else text[:end]).decode("utf-8", errors="replace")
    shown: int = min(ctype.count, MAX_ELEMENTS)
    values: list[Any] = [decode(element, data[index * element.size:], describe_pointer) for index in range(shown)]
    if shown < ctype.count:
        return {"elements": values, "shown": shown, "total": ctype.count}
    return values
