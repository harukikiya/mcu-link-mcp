"""フォールトのレジスタを、言葉で説明するモジュールです。

フォールトとは
--------------
存在しない番地を読む、変な命令を実行する、といった「続けられない失敗」が起きると、Cortex-M は
HardFault などの例外に飛びます。何が起きたかは、いくつかのレジスタの印（ビット）に残ります。

- **CFSR**：失敗の種類です（メモリ保護・バス・命令の 3 つに分かれます）
- **HFSR**：HardFault になった理由です
- **BFAR・MMFAR**：失敗した読み書きの番地です（「有効」の印が立っているときだけ正しい値です）
- **SFSR・SFAR**：TrustZone（Secure と Non-secure の区切り）の違反です

印は、プログラムが消すかリセットするまで残ります。前に起きたフォールトの印が残っていることもあります。

このモジュールは pyOCD にも MCP にも依存しません。
"""
from __future__ import annotations

from typing import Any

#: フォールトの例外の番号です（HardFault、MemManage、BusFault、UsageFault、SecureFault）。
FAULT_EXCEPTIONS: range = range(3, 8)

#: フォールトのレジスタの番地です（Armv8-M のマニュアルで決まっています）。
FAULT_REGISTERS: dict[str, int] = {
    "CFSR": 0xE000ED28, "HFSR": 0xE000ED2C, "MMFAR": 0xE000ED34, "BFAR": 0xE000ED38,
    "SFSR": 0xE000EDE4, "SFAR": 0xE000EDE8,
}

#: CFSR の印と、その意味です。
_CFSR_BITS: dict[int, tuple[str, str]] = {
    0: ("IACCVIOL", "実行が許されていない番地の命令を取り出そうとしました（MPU の違反）"),
    1: ("DACCVIOL", "読み書きが許されていない番地に触りました（MPU の違反）"),
    3: ("MUNSTKERR", "例外から戻るときに、スタックを読めませんでした"),
    4: ("MSTKERR", "例外に入るときに、スタックに積めませんでした（スタックのあふれが疑わしいです）"),
    5: ("MLSPERR", "小数のレジスタをスタックに積めませんでした"),
    8: ("IBUSERR", "命令を取り出すときに、バスのエラーが起きました（関数ポインタの値がおかしいときなど）"),
    9: ("PRECISERR", "読み書きでバスのエラーが起きました（存在しない番地、クロックの入っていない周辺回路など）"),
    10: ("IMPRECISERR", "書き込みでバスのエラーが起きました（エラーが遅れて届くので、原因の命令は少し前にあります）"),
    11: ("UNSTKERR", "例外から戻るときに、スタックを読めませんでした"),
    12: ("STKERR", "例外に入るときに、スタックに積めませんでした（スタックのあふれが疑わしいです）"),
    13: ("LSPERR", "小数のレジスタをスタックに積めませんでした"),
    16: ("UNDEFINSTR", "知らない命令を実行しようとしました（関数ポインタの間違い、壊れたコードなど）"),
    17: ("INVSTATE", "Thumb の印のない番地に飛びました（関数ポインタが NULL のときによく起きます）"),
    18: ("INVPC", "例外から戻る値（EXC_RETURN）がおかしくなっています"),
    19: ("NOCP", "使えない演算器の命令を実行しました（FPU を有効にする前に小数の計算をしたときなど）"),
    20: ("STKOF", "スタックの下限（MSPLIM・PSPLIM）を超えました（スタックのあふれ）"),
    24: ("UNALIGNED", "そろっていない番地を読み書きしました"),
    25: ("DIVBYZERO", "0 で割りました"),
}

_HFSR_BITS: dict[int, tuple[str, str]] = {
    1: ("VECTTBL", "ベクタテーブルを読めませんでした（VTOR の値がおかしいかもしれません）"),
    30: ("FORCED", "ほかのフォールト（CFSR）を処理できず、HardFault になりました"),
    31: ("DEBUGEVT", "デバッガがつながっていないときに、BKPT 命令などが実行されました"),
}

_SFSR_BITS: dict[int, tuple[str, str]] = {
    0: ("INVEP", "Non-secure から、入り口でない Secure の関数を呼びました"),
    1: ("INVIS", "例外のスタックの目印が合いません"),
    2: ("INVER", "例外から戻る値（EXC_RETURN）が、Secure の状態と合いません"),
    3: ("AUVIOL", "Non-secure から、Secure の番地に触りました"),
    4: ("INVTRAN", "Secure から Non-secure への移り方が正しくありません"),
    5: ("LSPERR", "小数のレジスタをスタックに積めませんでした"),
    7: ("LSERR", "小数のレジスタの退避の状態がおかしくなっています"),
}

#: BFAR・MMFAR・SFAR の値が正しいことを示す印です（CFSR と SFSR のビットの番号）。
_BFAR_VALID, _MMFAR_VALID, _SFAR_VALID = 15, 7, 6

#: レジスタをスタックに積めなかったことを示す、CFSR の印です（MSTKERR、STKERR、STKOF）。
_STACKING_FAILED: int = 1 << 4 | 1 << 12 | 1 << 20

#: エラーが遅れて届いたことを示す、CFSR の印です（IMPRECISERR）。
_IMPRECISE: int = 1 << 10


def explain(values: dict[str, int]) -> dict[str, Any]:
    """フォールトのレジスタの値を、印の名前と説明に変えます。

    Args:
        values: ``FAULT_REGISTERS`` の名前と値の対応です。

    Returns:
        ``causes``（印の名前と説明の一覧）と、分かるときは ``address``（失敗した読み書きの番地）、
        レジスタの値そのもの（``registers``）です。印が 1 つもなければ ``causes`` は空です。
    """
    cfsr, hfsr, sfsr = values.get("CFSR", 0), values.get("HFSR", 0), values.get("SFSR", 0)
    causes: list[str] = [
        f"{name}：{meaning}"
        for bits, value in ((_CFSR_BITS, cfsr), (_HFSR_BITS, hfsr), (_SFSR_BITS, sfsr))
        for bit, (name, meaning) in bits.items() if value >> bit & 1
    ]
    result: dict[str, Any] = {
        "causes": causes,
        "registers": {name: f"0x{value:08x}" for name, value in values.items()},
    }
    for valid, name in ((cfsr >> _BFAR_VALID & 1, "BFAR"), (cfsr >> _MMFAR_VALID & 1, "MMFAR"),
                        (sfsr >> _SFAR_VALID & 1, "SFAR")):
        if valid and name in values:
            result["address"] = f"0x{values[name]:08x}"
            break
    return result


def summarize(values: dict[str, int], fault: str, where: str) -> str:
    """フォールトの種類と場所を、文にまとめます。場所がどれくらい当てになるかも書きます。

    Args:
        values: ``FAULT_REGISTERS`` の名前と値の対応です。
        fault: フォールトの名前（HardFault など）です。
        where: 割り込まれた場所（スタックに積まれた PC の場所）の書き方です。
    """
    cfsr: int = values.get("CFSR", 0)
    if cfsr & _STACKING_FAILED:
        return (
            f"{fault} が起きました。レジスタをスタックに積めなかったので、原因の場所（{where}）は"
            "正しくないかもしれません。スタックのあふれが疑わしいです。"
        )
    if cfsr & _IMPRECISE:
        return f"{fault} が起きました。原因は、{where}より少し前の書き込みです。"
    return f"{fault} が起きました。原因の場所は {where}です。"
