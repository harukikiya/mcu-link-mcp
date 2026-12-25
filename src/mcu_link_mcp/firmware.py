"""ビルドした ELF を読み、名前・番地・行番号・型の対応を調べるモジュールです。

ELF とは
--------
コンパイラとリンカが作る、実行ファイルの形式です。機械語のほかに、次の情報が入っています。

- **シンボルテーブル**：関数や変数の名前と番地の一覧です
- **DWARF**：デバッグ情報の決まった形式です。番地と行番号の対応、変数の型、関数の呼び出し元のたどり方があります

チップの中には機械語しかないので、「``s_status`` の値は？」「止まった場所は何行目？」に答えるには、
チップから読んだものと、この ELF を突き合わせます。

リンカが捨てた関数の情報に注意
------------------------------
使われない関数は、リンカが捨てます（``--gc-sections``）。ところが、その関数の行番号や変数の情報は、番地が 0 のまま
ELF に残ります。何もせずに使うと、存在しない場所（番地 0 の近く）にブレークポイントを置いてしまいます。
そこで、シンボルテーブルにある関数と変数の範囲に入るものだけを使います。

このモジュールは pyOCD にも MCP にも依存しません。
"""
from __future__ import annotations

import bisect
import io
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import Any

from elftools.common.exceptions import DWARFError, ELFError
from elftools.dwarf.compileunit import CompileUnit
from elftools.dwarf.descriptions import describe_form_class
from elftools.dwarf.die import DIE
from elftools.dwarf.dwarf_expr import DWARFExprParser
from elftools.dwarf.locationlists import LocationEntry, LocationParser
from elftools.elf.elffile import ELFFile

from mcu_link_mcp.errors import McuLinkError
from mcu_link_mcp.values import CType, Member

#: メモリを読む関数です（番地と長さを受け取り、バイトの並びを返します）。
ReadMemory = Callable[[int, int], bytes]

#: 型の修飾（const など）です。読み解き方には関係しないので、外して中の型を見ます。
_QUALIFIERS: frozenset[str] = frozenset(
    {"DW_TAG_const_type", "DW_TAG_volatile_type", "DW_TAG_restrict_type", "DW_TAG_atomic_type"}
)

#: 変数の式（``app.c::s_status.count`` や ``s_ring[3]`` など）の形です。
_EXPRESSION = re.compile(
    r"(?:(?P<scope>[^:\s]+)::)?(?P<name>[A-Za-z_]\w*)(?P<path>(?:\.\w+|->\w+|\[\d+\])*)"
)
_PATH_STEP = re.compile(r"\.(?P<member>\w+)|->(?P<through>\w+)|\[(?P<index>\d+)\]")
_FILE_LINE = re.compile(r"(?P<file>.+\.\w+):(?P<line>\d+)")
_SYMBOL_OFFSET = re.compile(r"(?P<name>[A-Za-z_]\w*)(?:\+(?P<offset>0[xX][0-9a-fA-F]+|\d+))?")

#: 指定された行にコードがないとき、何行先まで探すかです（コメントや宣言の行を指定されたときのため）。
_LINE_SEARCH: int = 20


@dataclass(frozen=True)
class Function:
    """シンボルテーブルの関数 1 つです。"""

    name: str
    #: 先頭の番地です。シンボルテーブルでは Thumb 命令の印として最下位のビットが 1 ですが、ここでは落としてあります。
    address: int
    size: int
    #: 弱いシンボル（ほかに同じ名前があれば譲る。割り込みの関数の既定の名前など）なら True です。
    weak: bool = False


@dataclass(frozen=True)
class Variable:
    """決まった番地にある変数（グローバル変数と static 変数）です。"""

    name: str
    address: int
    #: 定義しているソースファイルのパスと、関数の中の static 変数なら関数の名前です。
    file: str
    function: str | None
    die: DIE

    @property
    def qualified_name(self) -> str:
        """同じ名前の変数があるときに、見分けられる書き方です（:meth:`Firmware.resolve_data` で使えます）。"""
        return f"{self.function or self.file}::{self.name}"

    def is_in(self, scope: str) -> bool:
        """関数の名前か、ソースファイルのパス（後ろの一部でもよい）が当てはまるかを返します。"""
        return scope == self.function or _ends_with(self.file, scope)


@dataclass(frozen=True)
class Row:
    """行番号の表の 1 行です。``start`` から ``end`` の手前までの命令が、``file`` の ``line`` 行目に対応します。"""

    start: int
    end: int
    file: str
    line: int
    is_statement: bool


@dataclass(frozen=True)
class UnwindRule:
    """ある命令で止まったときに、呼び出し元のレジスタを求める方法です。

    CFA（Canonical Frame Address）は、呼び出し元が関数を呼んだときのスタックポインタの値です。
    ``cfa_register`` の値に ``cfa_offset`` を足すと CFA になります。
    ``saved`` は、スタックに積まれたレジスタの番号と、CFA からの位置の対応です。
    """

    cfa_register: int
    cfa_offset: int
    saved: dict[int, int]


class Firmware:
    """ELF 1 つぶんの情報です。"""

    def __init__(self, path: Path, root: Path | None = None) -> None:
        """ELF を読み込みます。

        Args:
            path: ELF のパスです。
            root: ソースファイルのパスを短く見せるときの基準のフォルダです（省略すると、いまのフォルダ）。

        Raises:
            McuLinkError: ファイルがないか、Arm の 32 ビットの ELF ではないときです。
        """
        self.path: Path = path
        self._root: Path = (root or Path.cwd()).resolve()
        if not path.is_file():
            raise McuLinkError(f"ELF がありません：{path}。先にファームウェアをビルドしてください。")
        #: ファイルの更新日時です。ビルドし直したかどうかを、これで見分けます。
        self.modified: float = path.stat().st_mtime
        try:
            # 先に全部読み込みます。ファイルを開いたままにすると、ビルドし直したときに中身が食い違ったり、
            # Windows ではリンカが上書きできなくなったりするためです。
            self._elf = ELFFile(io.BytesIO(path.read_bytes()))
        except ELFError as exc:
            raise McuLinkError(f"{path} は ELF ではありません（{exc}）。") from exc
        if self._elf.elfclass != 32 or self._elf["e_machine"] != "EM_ARM" or not self._elf.little_endian:
            raise McuLinkError(f"{path} は、Arm の 32 ビットの ELF ではありません（{self._elf.get_machine_arch()}）。")

        #: フラッシュに書かれる内容（書く番地と中身）です。
        self.segments: list[tuple[int, bytes]] = [
            (segment["p_paddr"], segment.data())
            for segment in self._elf.iter_segments("PT_LOAD") if segment["p_filesz"]
        ]
        self.functions: list[Function] = []
        #: 変数のシンボルです（番地 → 名前）。
        self.objects: dict[int, str] = {}
        self._object_sizes: dict[int, int] = {}
        self._read_symbols()
        self._function_starts: list[int] = [function.address for function in self.functions]

    # ------------------------------------------------------------------
    # シンボルテーブル
    # ------------------------------------------------------------------

    def _read_symbols(self) -> None:
        table = self._elf.get_section_by_name(".symtab")
        if table is None:
            raise McuLinkError(
                f"{self.path} にシンボルがありません（strip されています）。strip する前の ELF を指定してください。"
            )
        by_address: dict[int, Function] = {}
        for symbol in table.iter_symbols():
            kind: str = symbol["st_info"]["type"]
            if symbol["st_shndx"] == "SHN_UNDEF":
                continue
            if kind == "STT_FUNC":
                function = Function(
                    symbol.name, symbol["st_value"] & ~1, symbol["st_size"],
                    weak=symbol["st_info"]["bind"] == "STB_WEAK",
                )
                known: Function | None = by_address.get(function.address)
                if known is None or _preference(function) < _preference(known):
                    by_address[function.address] = function
            elif kind == "STT_OBJECT" and symbol["st_size"]:
                self.objects.setdefault(symbol["st_value"], symbol.name)
                self._object_sizes.setdefault(symbol["st_value"], symbol["st_size"])
        self.functions = sorted(by_address.values(), key=lambda function: function.address)

    def function_at(self, address: int) -> Function | None:
        """番地を含む関数を返します。"""
        index: int = bisect.bisect_right(self._function_starts, address) - 1
        if index < 0:
            return None
        function: Function = self.functions[index]
        # 大きさが 0 の関数（アセンブリで大きさを書いていないもの）は、先頭の番地だけを関数とみなします。
        return function if address < function.address + max(function.size, 2) else None

    def name_of(self, address: int) -> str | None:
        """関数か変数の名前を返します。途中の番地なら ``名前+位置`` です。"""
        function: Function | None = self.function_at(address & ~1)
        if function is not None:
            offset: int = (address & ~1) - function.address
            return f"{function.name}+0x{offset:x}" if offset else function.name
        for start, name in self.objects.items():
            if start <= address < start + self._object_sizes[start]:
                return name if address == start else f"{name}+0x{address - start:x}"
        return None

    def describe(self, address: int) -> dict[str, str]:
        """コードの番地を、関数の名前とソースの場所で説明します。分からない項目は入れません。"""
        result: dict[str, str] = {"address": f"0x{address:08x}"}
        name: str | None = self.name_of(address)
        if name is not None:
            result["function"] = name
        row: Row | None = self.row_at(address)
        if row is not None:
            result["source"] = f"{row.file}:{row.line}"
        return result

    def search(self, text: str, limit: int) -> tuple[list[dict[str, Any]], int]:
        """名前の一部で、関数と変数を探します。

        Returns:
            見つかったもの（多くても ``limit`` 件）と、全体の件数です。
        """
        wanted: str = text.lower()
        found: list[dict[str, Any]] = []
        for function in self.functions:
            if wanted in function.name.lower():
                place: dict[str, str] = self.describe(function.address)
                place.pop("function", None)  # 名前と同じなので、省きます
                found.append({"kind": "function", "name": function.name, "size": function.size, **place})
        for name, variables in self.variables.items():
            if wanted in name.lower():
                found.extend(
                    {"kind": "variable", "name": name, "address": f"0x{variable.address:08x}",
                     "type": self.type_of(variable.die).name, "defined_in": variable.function or variable.file}
                    for variable in variables
                )
        # 名前がそのまま一致するものを先に、あとは短い順に並べます。
        found.sort(key=lambda item: (item["name"].lower() != wanted, len(item["name"]), item["name"]))
        return found[:limit], len(found)

    # ------------------------------------------------------------------
    # 行番号
    # ------------------------------------------------------------------

    @cached_property
    def _compile_units(self) -> list[CompileUnit]:
        if not self._elf.has_dwarf_info():
            return []
        return list(self._elf.get_dwarf_info().iter_CUs())

    @cached_property
    def rows(self) -> list[Row]:
        """番地の順に並べた、行番号の表です。"""
        rows: list[Row] = []
        for unit in self._compile_units:
            program = self._elf.get_dwarf_info().line_program_for_CU(unit)
            if program is None:
                continue
            files: list[str] = self._line_program_files(unit, program)
            sequence: list[Any] = []
            for entry in program.get_entries():
                if entry.state is None:
                    continue
                sequence.append(entry.state)
                if entry.state.end_sequence:
                    # 1 つの関数のぶんがそろいました。リンカが捨てた関数のものなら、使いません。
                    if self.function_at(sequence[0].address) is not None:
                        rows.extend(_rows_of(sequence, files))
                    sequence = []
        rows.sort(key=lambda row: row.start)
        return rows

    @cached_property
    def _row_starts(self) -> list[int]:
        return [row.start for row in self.rows]

    def _line_program_files(self, unit: CompileUnit, program: Any) -> list[str]:
        """行番号の表のファイルの番号を、見せるためのパスに変える一覧を作ります。"""
        directories: list[str] = [_text(directory) for directory in program["include_directory"]]
        base: str = _text(_value(unit.get_top_DIE(), "DW_AT_comp_dir") or "")
        # 番号の数え方が、DWARF の版で違います。5 では 0 番からで（フォルダの 0 番はビルドした場所）、
        # 4 までは 1 番からです。
        files: list[str] = []
        if program["version"] < 5:
            directories.insert(0, base)
            files.append("")
        for entry in program["file_entry"]:
            index: int = entry["dir_index"]
            directory: str = directories[index] if index < len(directories) else ""
            path: PurePosixPath = PurePosixPath(base) / directory / _text(entry["name"])
            files.append(self._shorten(path))
        return files

    def _shorten(self, path: PurePosixPath) -> str:
        """基準のフォルダの中のファイルなら、そこからの相対パスにします。"""
        absolute: Path = Path(path)
        if absolute.is_absolute() and absolute.is_relative_to(self._root):
            return absolute.relative_to(self._root).as_posix()
        return str(path)

    def row_at(self, address: int) -> Row | None:
        """番地に対応する行を返します。"""
        index: int = bisect.bisect_right(self._row_starts, address) - 1
        while index >= 0:
            row: Row = self.rows[index]
            if row.start <= address < row.end:
                return row
            if row.end <= address and row.start < address:
                return None
            index -= 1  # 幅が 0 の行（同じ番地に行が 2 つあるとき）を飛ばします
        return None

    # ------------------------------------------------------------------
    # ブレークポイントを置く場所
    # ------------------------------------------------------------------

    def resolve_code(self, location: str) -> list[int]:
        """コードの場所の書き方を、番地に変えます。

        Args:
            location: 次のどれかです。

                - 関数の名前（``main``）：引数やローカル変数が読めるように、関数の準備が終わった場所にします
                - ファイルと行（``app.c:120``）：その行にコードがなければ、次にコードがある行にします
                - 番地（``0x404``）

        Returns:
            番地の一覧です。ふつうは 1 つですが、行のコードが複数の関数に埋め込まれているときは、いくつか返します。

        Raises:
            McuLinkError: 見つからないときです。
        """
        text: str = location.strip()
        address: int | None = parse_number(text)
        if address is not None:
            return [address & ~1]
        match: re.Match[str] | None = _FILE_LINE.fullmatch(text)
        if match is not None:
            return self._resolve_line(match["file"], int(match["line"]))
        function: Function | None = next((item for item in self.functions if item.name == text), None)
        if function is None:
            raise McuLinkError(f"関数がありません：{text}。{self._suggest_functions(text)}")
        return [self.body_start(function)]

    def _suggest_functions(self, text: str) -> str:
        near: list[str] = [item.name for item in self.functions if text.lower() in item.name.lower()][:5]
        if near:
            return f"似た名前：{', '.join(near)}"
        return (
            "find_symbol で名前を探すか、「ファイル名:行番号」で指定してください"
            "（使われない関数は、リンカが捨てています）。"
        )

    def body_start(self, function: Function) -> int:
        """関数の準備（レジスタを積む、引数を置く）が終わる番地を返します。

        コンパイラは、行番号の表に、関数の始まりの行と、準備が終わったあとの行を続けて書きます
        （準備のない関数でも、同じ番地で 2 行書きます）。そこで、2 つ目の行の先頭にします（GDB と同じ考え方です）。
        アセンブリの関数には準備がないので、先頭の番地のままにします。
        """
        first: int = bisect.bisect_left(self._row_starts, function.address)
        last: int = bisect.bisect_left(self._row_starts, function.address + function.size)
        rows: list[Row] = [row for row in self.rows[first:last] if row.is_statement and row.line]
        if len(rows) < 2 or PurePosixPath(rows[0].file).suffix.lower() in (".s", ".asm"):
            return function.address
        return rows[1].start

    def _resolve_line(self, file: str, line: int) -> list[int]:
        files: set[str] = {row.file for row in self.rows if _ends_with(row.file, file)}
        rows: list[Row] = [row for row in self.rows if row.is_statement and row.file in files]
        if not rows:
            raise McuLinkError(f"{file} のコードは、この ELF にありません。ファイル名を確かめてください。")
        if len(files) > 1:
            raise McuLinkError(
                f"{file} は複数あります：{', '.join(sorted(files))}。フォルダ名も付けて指定してください。"
            )
        lines: list[int] = sorted({row.line for row in rows if line <= row.line <= line + _LINE_SEARCH})
        if not lines:
            raise McuLinkError(
                f"{file} の {line} 行目から {_LINE_SEARCH} 行先までに、コードがありません"
                "（コメントや宣言だけの場所か、リンカが捨てた関数です）。"
            )
        # 同じ行のコードが 1 つの関数の中に何か所かあるとき（for 文など）は、いちばん手前だけにします。
        first: dict[int, int] = {}
        for row in rows:
            function: Function | None = self.function_at(row.start)
            if row.line == lines[0] and function is not None:
                # 関数の始まりの行なら、関数の名前で指定されたときと同じく、準備が終わった場所にします。
                start: int = self.body_start(function) if row.start == function.address else row.start
                first[function.address] = min(first.get(function.address, start), start)
        return sorted(first.values())

    # ------------------------------------------------------------------
    # 変数と型
    # ------------------------------------------------------------------

    @cached_property
    def variables(self) -> dict[str, list[Variable]]:
        """名前ごとの、グローバル変数と static 変数です。"""
        found: dict[str, list[Variable]] = {}
        for unit in self._compile_units:
            top: DIE = unit.get_top_DIE()
            folder: str = _text(_value(top, "DW_AT_comp_dir") or "")
            file: str = self._shorten(PurePosixPath(folder) / _text(_value(top, "DW_AT_name") or ""))
            for die, function in _iterate_scopes(top):
                if die.tag != "DW_TAG_variable":
                    continue
                address: int | None = _static_address(die)
                name: str | None = _name(die)
                symbol: str | None = self.objects.get(address) if address is not None else None
                if name is None or address is None or symbol is None:
                    continue
                # リンカが捨てた変数は、番地が 0 のまま残っています。番地 0 には、ふつうベクタテーブルがあるので、
                # 名前も合うものだけを使います（関数の中の static 変数のシンボルは、calls.0 のような名前です）。
                if address == 0 and name not in symbol:
                    continue
                known: list[Variable] = found.setdefault(name, [])
                if all(variable.address != address for variable in known):
                    known.append(Variable(name, address, file, function, die))
        return found

    def resolve_data(self, expression: str, read: ReadMemory) -> tuple[int, CType]:
        """変数の式を、番地と型に変えます。

        Args:
            expression: 変数の名前と、その中の場所です（``s_status.count``、``s_ring[3]``、``s_current->mode`` など）。
                同じ名前の static 変数があるときは、``app.c::s_status`` のように、ファイルか関数の名前を付けます。
            read: ``->`` をたどるときに、ポインタの値を読むための関数です。

        Raises:
            McuLinkError: 変数やメンバーがないときです。
        """
        match: re.Match[str] | None = _EXPRESSION.fullmatch(expression.strip())
        if match is None:
            raise McuLinkError(
                f"変数の書き方が分かりません：{expression}。s_status、s_status.count、s_ring[3]、s_current->mode、"
                "app.c::s_status のように書いてください。"
            )
        variable: Variable = self._find_variable(match["name"], match["scope"])
        return self.follow(variable.address, self.type_of(variable.die), match["path"], match["name"], read)

    def _find_variable(self, name: str, scope: str | None) -> Variable:
        candidates: list[Variable] = self.variables.get(name, [])
        if scope is not None:
            candidates = [item for item in candidates if item.is_in(scope)]
        if len(candidates) == 1:
            return candidates[0]
        if candidates:
            names: str = "、".join(item.qualified_name for item in candidates)
            raise McuLinkError(f"{name} は複数あります：{names}。どれかを、この書き方で指定してください。")
        near: list[str] = [item for item in self.variables if name.lower() in item.lower()][:5]
        hint: str = f"似た名前：{', '.join(near)}" if near else "find_symbol で名前を探してください。"
        raise McuLinkError(f"変数がありません：{f'{scope}::' if scope else ''}{name}。{hint}")

    def follow(self, address: int, ctype: CType, path: str, name: str, read: ReadMemory) -> tuple[int, CType]:
        """``.member``・``->member``・``[番号]`` をたどって、番地と型を求めます。"""
        for step in _PATH_STEP.finditer(path):
            if step["index"] is not None:
                address, ctype, name = _follow_index(address, ctype, int(step["index"]), name, read)
                continue
            if step["through"] is not None:
                if ctype.kind != "pointer" or ctype.target is None:
                    raise McuLinkError(
                        f"{name} はポインタではありません（{ctype.name}）。-> の代わりに . を使ってください。"
                    )
                address, ctype = int.from_bytes(read(address, 4), "little"), ctype.target()
                if address == 0:
                    raise McuLinkError(f"{name} は NULL なので、その先は読めません。")
            wanted: str = step["member"] or step["through"]
            if ctype.kind == "pointer":
                raise McuLinkError(f"{name} はポインタです（{ctype.name}）。. の代わりに -> を使ってください。")
            member: Member | None = ctype.member(wanted)
            if member is None:
                known: str = "、".join(item.name for item in ctype.members if item.name) or "（メンバーなし）"
                raise McuLinkError(f"{name}（{ctype.name}）に {wanted} はありません。あるもの：{known}")
            if member.bit_offset is not None:
                raise McuLinkError(f"{name}.{wanted} はビットフィールドです。{name} を丸ごと読んでください。")
            address, ctype, name = address + member.offset, member.type, f"{name}.{wanted}"
        return address, ctype

    def type_of(self, die: DIE) -> CType:
        """変数・メンバー・ポインタなどの DIE（DWARF の項目）が指す型を、:class:`CType` に変えます。"""
        target: DIE | None = _reference(die, "DW_AT_type")
        return _build_type(target) if target is not None else CType("unknown", "void", 0)

    # ------------------------------------------------------------------
    # 呼び出し元のたどり方と、ローカル変数
    # ------------------------------------------------------------------

    @cached_property
    def _frame_entries(self) -> list[Any]:
        """関数ごとの「呼び出し元のたどり方」（FDE）を、番地の順に並べたものです。"""
        if not self._elf.has_dwarf_info():
            return []
        dwarf = self._elf.get_dwarf_info()
        entries: list[Any] = []
        if dwarf.has_CFI():
            entries = dwarf.CFI_entries()
        elif dwarf.has_EH_CFI():
            entries = dwarf.EH_CFI_entries()
        # CIE（共通の部分）には initial_location がありません。リンカが捨てた関数のものも除きます。
        found: list[Any] = [
            entry for entry in entries
            if "initial_location" in entry.header and self.function_at(entry["initial_location"]) is not None
        ]
        return sorted(found, key=lambda entry: entry["initial_location"])

    def unwind_rule(self, address: int) -> UnwindRule | None:
        """番地で止まったときの、呼び出し元のたどり方を返します。情報がなければ ``None`` です。"""
        index: int = bisect.bisect_right(
            self._frame_entries, address, key=lambda entry: entry["initial_location"],
        ) - 1
        if index < 0:
            return None
        entry: Any = self._frame_entries[index]
        if address >= entry["initial_location"] + entry["address_range"]:
            return None
        rows: list[dict[Any, Any]] = [row for row in entry.get_decoded().table if row["pc"] <= address]
        if not rows or rows[-1]["cfa"].reg is None:
            return None
        saved: dict[int, int] = {
            register: rule.arg for register, rule in rows[-1].items()
            if isinstance(register, int) and rule.type == "OFFSET"
        }
        return UnwindRule(rows[-1]["cfa"].reg, rows[-1]["cfa"].offset, saved)

    def locals_at(self, address: int, registers: dict[int, int], cfa: int | None) -> list[tuple[str, int, CType] | str]:
        """番地で見えているローカル変数と引数を返します。

        Args:
            address: 止まっている命令の番地です。
            registers: そのときのレジスタの値です（分かっているものだけ）。
            cfa: そのときの CFA です（分からなければ ``None``）。

        Returns:
            メモリにある変数は（名前、番地、型）の組、読めない変数は名前だけを並べたものです。
            読めないのは、最適化でレジスタに置かれたり、消されたりした変数です。
        """
        function: DIE | None = self._function_die_at(address)
        if function is None:
            return []
        base: int | None = self._frame_base(function, address, registers, cfa)
        result: list[tuple[str, int, CType] | str] = []
        for die in _visible_variables(function, address):
            name: str | None = _name(die)
            if name is None or _static_address(die) is not None:
                continue
            place: int | None = self._evaluate(self._location(die, address), registers, cfa, base)
            result.append(name if place is None else (name, place, self.type_of(die)))
        return result

    def _function_die_at(self, address: int) -> DIE | None:
        for unit in self._compile_units:
            for die in unit.get_top_DIE().iter_children():
                if die.tag == "DW_TAG_subprogram" and _covers(die, address):
                    return die
        return None

    def _frame_base(self, function: DIE, address: int, registers: dict[int, int], cfa: int | None) -> int | None:
        """ローカル変数の位置の基準になる番地（フレームベース）を求めます。"""
        operations: list[Any] | None = self._location(function, address, "DW_AT_frame_base")
        if operations and operations[0].op_name.startswith("DW_OP_reg"):
            # clang は「このレジスタの値が基準」と書きます（GCC は CFA を基準にします）。
            return registers.get(operations[0].op - 0x50)
        return self._evaluate(operations, registers, cfa, None)

    def _location(self, die: DIE, address: int, attribute: str = "DW_AT_location") -> list[Any] | None:
        """変数の置き場所の式を取り出します。番地によって変わるときは、いまの番地のものを選びます。"""
        found = die.attributes.get(attribute)
        if found is None:
            return None
        dwarf = self._elf.get_dwarf_info()
        parser = LocationParser(dwarf.location_lists())
        try:
            if not parser.attribute_has_location(found, die.cu["version"]):
                return None
            location = parser.parse_from_attribute(found, die.cu["version"], die)
        except (DWARFError, KeyError, NotImplementedError):
            return None
        if not isinstance(location, list):
            return _parse_expression(die, location.loc_expr)
        start: int = _value(die.cu.get_top_DIE(), "DW_AT_low_pc") or 0
        for entry in location:
            if isinstance(entry, LocationEntry):
                shift: int = 0 if entry.is_absolute else start
                if entry.begin_offset + shift <= address < entry.end_offset + shift:
                    return _parse_expression(die, entry.loc_expr)
        return None

    @staticmethod
    def _evaluate(operations: list[Any] | None, registers: dict[int, int],
                  cfa: int | None, base: int | None) -> int | None:
        """置き場所の式から番地を求めます。メモリにある変数（よくある 3 つの形）だけに対応します。"""
        if not operations or len(operations) != 1:
            return None
        operation = operations[0]
        name: str = operation.op_name
        if name == "DW_OP_call_frame_cfa":
            return cfa
        if name == "DW_OP_fbreg":
            return None if base is None else base + operation.args[0]
        if name.startswith("DW_OP_breg") and name != "DW_OP_bregx":
            value: int | None = registers.get(operation.op - 0x70)
            return None if value is None else value + operation.args[0]
        return None


# -----------------------------------------------------------------------------
# 小さな道具
# -----------------------------------------------------------------------------

def parse_number(text: str) -> int | None:
    """``0x`` で始まる 16 進数か 10 進数を読みます。数でなければ ``None`` です。"""
    try:
        return int(text, 0)
    except ValueError:
        return None


def parse_symbol_offset(text: str) -> tuple[str, int] | None:
    """``s_ring+4`` のような書き方を、名前と位置に分けます。"""
    match: re.Match[str] | None = _SYMBOL_OFFSET.fullmatch(text.strip())
    if match is None:
        return None
    return match["name"], int(match["offset"], 0) if match["offset"] else 0


def _preference(function: Function) -> tuple[bool, bool, str]:
    """同じ番地に名前がいくつもあるときに、どれを見せるかの順番です。

    割り込みの既定の関数には、使っていない割り込みの名前が何十個も同じ番地に付いています。
    弱くないもの、``Default`` の付くもの、の順に選びます。
    """
    return function.weak, "default" not in function.name.lower(), function.name


def _ends_with(path: str, wanted: str) -> bool:
    """パスの後ろの部分が当てはまるかを返します（``app.c`` は ``src/app.c`` に当てはまります）。"""
    parts: tuple[str, ...] = PurePosixPath(wanted.replace("\\", "/")).parts
    return bool(parts) and PurePosixPath(path).parts[-len(parts):] == parts


def _text(value: bytes | str) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value


def _rows_of(states: list[Any], files: list[str]) -> Iterator[Row]:
    """1 つの関数のぶんの行番号の表を、範囲の形に直します。"""
    for state, following in zip(states, states[1:], strict=False):
        file: str = files[state.file] if state.file < len(files) else ""
        yield Row(state.address, following.address, file, state.line, state.is_stmt)


def _value(die: DIE, name: str) -> Any:
    attribute = die.attributes.get(name)
    return attribute.value if attribute is not None else None


def _reference(die: DIE, name: str) -> DIE | None:
    """別の DIE を指す項目をたどります。自分になければ、宣言や元の定義のほうも見ます。"""
    if name in die.attributes:
        return die.get_DIE_from_attribute(name)
    for link in ("DW_AT_specification", "DW_AT_abstract_origin"):
        if link in die.attributes:
            return _reference(die.get_DIE_from_attribute(link), name)
    return None


def _name(die: DIE) -> str | None:
    value: Any = _value(die, "DW_AT_name")
    if value is not None:
        return _text(value)
    for link in ("DW_AT_specification", "DW_AT_abstract_origin"):
        if link in die.attributes:
            return _name(die.get_DIE_from_attribute(link))
    return None


def _iterate_scopes(die: DIE, function: str | None = None) -> Iterator[tuple[DIE, str | None]]:
    """変数を探すために、関数とブロックの中をたどります。型の中には入りません。"""
    for child in die.iter_children():
        yield child, function
        if child.tag == "DW_TAG_subprogram":
            yield from _iterate_scopes(child, _name(child))
        elif child.tag in ("DW_TAG_lexical_block", "DW_TAG_inlined_subroutine"):
            yield from _iterate_scopes(child, function)


def _covers(die: DIE, address: int) -> bool:
    """DIE の番地の範囲に、番地が入っているかを返します。"""
    low: Any = _value(die, "DW_AT_low_pc")
    high = die.attributes.get("DW_AT_high_pc")
    if low is None or high is None:
        return False
    # high_pc は、番地そのものか、low_pc からの長さです（書き方の種類で見分けます）。
    end: int = high.value if describe_form_class(high.form) == "address" else low + high.value
    return low <= address < end


def _visible_variables(scope: DIE, address: int) -> Iterator[DIE]:
    """番地で見えている引数とローカル変数をたどります。範囲の外のブロックには入りません。"""
    for child in scope.iter_children():
        if child.tag in ("DW_TAG_formal_parameter", "DW_TAG_variable"):
            yield child
        elif child.tag == "DW_TAG_lexical_block" and _covers(child, address):
            yield from _visible_variables(child, address)


def _parse_expression(die: DIE, expression: list[int]) -> list[Any]:
    return DWARFExprParser(die.cu.structs).parse_expr(expression)


def _static_address(die: DIE) -> int | None:
    """決まった番地にある変数なら、その番地を返します。"""
    location = die.attributes.get("DW_AT_location")
    if location is None or not isinstance(location.value, list):
        return None
    operations: list[Any] = _parse_expression(die, location.value)
    if len(operations) != 1:
        return None
    if operations[0].op_name == "DW_OP_addr":
        return operations[0].args[0]
    if operations[0].op_name == "DW_OP_addrx":  # clang の DWARF 5 は、番地を別の表に置きます
        return die.dwarfinfo.get_addr(die.cu, operations[0].args[0])
    return None


def _follow_index(address: int, ctype: CType, index: int, name: str, read: ReadMemory) -> tuple[int, CType, str]:
    """``[番号]`` をたどります。ポインタなら、指す先を配列とみなします（C と同じです）。"""
    if ctype.kind == "pointer" and ctype.target is not None:
        element: CType = ctype.target()
        address = int.from_bytes(read(address, 4), "little")
        if address == 0:
            raise McuLinkError(f"{name} は NULL なので、その先は読めません。")
    elif ctype.kind == "array" and ctype.element is not None:
        element = ctype.element
        if ctype.count and index >= ctype.count:
            raise McuLinkError(
                f"{name} の要素は {ctype.count} 個です（0〜{ctype.count - 1}）。[{index}] は範囲の外です。"
            )
    else:
        raise McuLinkError(f"{name} は配列ではありません（{ctype.name}）。")
    return address + index * element.size, element, f"{name}[{index}]"


def _build_type(die: DIE) -> CType:
    """型の DIE を :class:`CType` に変えます。"""
    inner: DIE | None
    if die.tag == "DW_TAG_typedef" or die.tag in _QUALIFIERS:
        inner = _reference(die, "DW_AT_type")
        if inner is None:
            return CType("unknown", _name(die) or "void", 0)
        actual: CType = _build_type(inner)
        name: str = _name(die) or actual.name
        # uint8_t などは文字ではなく数として扱いたいので、char かどうかは、もとの型の名前で見分けています
        # （_base_kind）。
        return CType(actual.kind, name, actual.size, actual.members, actual.enumerators,
                     actual.element, actual.count, actual.target)

    size: int = _value(die, "DW_AT_byte_size") or 0
    if die.tag == "DW_TAG_base_type":
        return CType(_base_kind(die), _name(die) or "?", size)
    if die.tag == "DW_TAG_pointer_type":
        inner = _reference(die, "DW_AT_type")
        pointed: str = _type_name(inner)
        return CType("pointer", f"{pointed} *", size or 4,
                     target=(lambda: _build_type(inner)) if inner is not None else None)
    if die.tag == "DW_TAG_enumeration_type":
        names: dict[int, str] = {
            _value(child, "DW_AT_const_value"): _name(child) or "?"
            for child in die.iter_children() if child.tag == "DW_TAG_enumerator"
        }
        return CType("enum", _type_name(die), size, enumerators=names)
    if die.tag in ("DW_TAG_structure_type", "DW_TAG_union_type", "DW_TAG_class_type"):
        members: tuple[Member, ...] = tuple(
            _build_member(child) for child in die.iter_children() if child.tag == "DW_TAG_member"
        )
        return CType("struct", _type_name(die), size, members=members)
    if die.tag == "DW_TAG_array_type":
        return _build_array(die)
    return CType("unknown", _type_name(die), size)


def _type_name(die: DIE | None) -> str:
    """型の名前です。名前のない型は、種類だけを返します。"""
    if die is None:
        return "void"
    kinds: dict[str, str] = {
        "DW_TAG_structure_type": "struct", "DW_TAG_union_type": "union", "DW_TAG_class_type": "class",
        "DW_TAG_enumeration_type": "enum",
    }
    name: str | None = _name(die)
    if die.tag in kinds:
        return f"{kinds[die.tag]} {name or '（名前なし）'}"
    if name is not None:
        return name
    if die.tag == "DW_TAG_subroutine_type":
        return "（関数）"
    inner: DIE | None = _reference(die, "DW_AT_type")
    if die.tag == "DW_TAG_pointer_type":
        return f"{_type_name(inner)} *"
    prefix: dict[str, str] = {"DW_TAG_const_type": "const ", "DW_TAG_volatile_type": "volatile "}
    return prefix.get(die.tag, "") + _type_name(inner)


def _base_kind(die: DIE) -> Any:
    """基本の型の種類です。番号は DWARF で決まっています。"""
    if _name(die) == "char":
        return "char"
    encoding: int = _value(die, "DW_AT_encoding")
    return {2: "bool", 4: "float", 5: "int", 6: "int", 7: "uint", 8: "uint", 16: "uint"}.get(encoding, "unknown")


def _build_member(die: DIE) -> Member:
    location: Any = _value(die, "DW_AT_data_member_location")
    offset: int = location if isinstance(location, int) else 0
    target: DIE | None = _reference(die, "DW_AT_type")
    ctype: CType = _build_type(target) if target is not None else CType("unknown", "?", 0)
    name: str = _name(die) or ""
    width: int | None = _value(die, "DW_AT_bit_size")
    if width is None:
        return Member(name, offset, ctype)
    position: int | None = _value(die, "DW_AT_data_bit_offset")
    if position is None:
        # 古い書き方です。入れ物の上の端から数えた位置なので、下の端からの位置に直します。
        container: int = 8 * (_value(die, "DW_AT_byte_size") or ctype.size)
        position = 8 * offset + container - (_value(die, "DW_AT_bit_offset") or 0) - width
    return Member(name, offset, ctype, bit_offset=position, bit_size=width)


def _build_array(die: DIE) -> CType:
    inner: DIE | None = _reference(die, "DW_AT_type")
    element: CType = _build_type(inner) if inner is not None else CType("unknown", "?", 0)
    counts: list[int] = []
    for child in die.iter_children():
        if child.tag == "DW_TAG_subrange_type":
            count: Any = _value(child, "DW_AT_count")
            upper: Any = _value(child, "DW_AT_upper_bound")
            if count is None:
                count = upper + 1 if isinstance(upper, int) else 0
            counts.append(count if isinstance(count, int) else 0)
    base: str = element.name
    suffix: str = ""
    # int a[2][3] は「int の 3 個の並び」の 2 個の並びなので、内側（右）から組み立てます。
    for count in reversed(counts):
        suffix = f"[{count}]{suffix}"
        element = CType("array", f"{base}{suffix}", element.size * count, element=element, count=count)
    return element
