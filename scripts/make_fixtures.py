"""テスト用のファームウェア（ELF）と CMSIS-Pack を作り直すスクリプトです。

テストは、シミュレートしたチップ（tests/sim/）で本物の pyOCD を動かします。そのために要る次の 3 つを、
tests/fixtures/ の原稿から作ります。

- ``demo-clang.elf``：テスト用のファームウェア（``firmware/demo.c``）を clang でビルドしたもの
- ``demo-gcc.elf``：同じ原稿を Arm の GCC でビルドしたもの。NXP の SDK のプロジェクトは、ふつうこちらでビルドします
- ``Sim.SIM947_DFP.1.0.0.pack``：pyOCD に ``--pack`` で渡す CMSIS-Pack
  （フラッシュの書き方、周辺レジスタの説明、リセットの手順が入っています）

2 つのコンパイラでビルドするのは、変数の型や行番号の情報（DWARF）の書き方が、コンパイラによって違うためです。
テストは、両方の ELF で繰り返します。

使い方::

    uv run --group fixtures python scripts/make_fixtures.py

clang は、uv の依存（``ziglang``）に入っているものを使うので、ほかに何も入れなくても作れます。
GCC のほうは、環境変数 ``ARMGCC_DIR`` にコンパイラのフォルダを入れたときだけ作り直します
（MCUXpresso SDK のビルドが使うのと同じ名前の環境変数です）::

    ARMGCC_DIR=/path/to/arm-gnu-toolchain uv run --group fixtures python scripts/make_fixtures.py

いまの ``demo-gcc.elf`` は、GCC 15.2.1（xPack 15.2.1-1.1）で作りました。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

FIXTURES: Path = Path(__file__).resolve().parent.parent / "tests" / "fixtures"

#: CMSIS-Pack のファイル名です。
PACK_NAME: str = "Sim.SIM947_DFP.1.0.0.pack"

#: 両方のコンパイラに渡す指定です。
#: -O0 と -ffunction-sections は、MCUXpresso SDK の debug のビルドに合わせています。
COMMON_FLAGS: tuple[str, ...] = (
    "-mthumb", "-g", "-O0", "-std=gnu11", "-Wall", "-Wextra", "-Werror",
    "-ffreestanding", "-fno-builtin", "-ffunction-sections", "-fdata-sections",
    "-nostdlib", "-static", "-Wl,--gc-sections", "-Wl,--build-id=none",
    # ファイルの中の詰め物（ページの境目までの 0）をなくして、ELF を小さくします。
    "-Wl,-z,max-page-size=4",
)

#: clang（ziglang の中のもの）に渡す指定です。
CLANG_FLAGS: tuple[str, ...] = (
    "-target", "thumb-freestanding-eabi", "-mcpu=cortex_m33", "-fno-sanitize=all", "-fno-stack-protector",
)

#: GCC に渡す指定です。
GCC_FLAGS: tuple[str, ...] = ("-mcpu=cortex-m33", "-mfloat-abi=soft", "-fshort-enums")


def _run(command: list[str], cwd: Path) -> None:
    """コマンドを動かします。失敗したら、そこで止めます。"""
    print("$", " ".join(command))
    # 途中のファイルをホームのフォルダに書かないよう、zig のキャッシュは一時フォルダに置きます。
    with tempfile.TemporaryDirectory() as cache:
        env = {**os.environ, "ZIG_GLOBAL_CACHE_DIR": cache, "ZIG_LOCAL_CACHE_DIR": cache, "SOURCE_DATE_EPOCH": "0"}
        subprocess.run(command, cwd=cwd, env=env, check=True)


def _hide_paths(*places: tuple[Path, str]) -> list[str]:
    """ビルドした場所のパスを、ELF に残さないための指定です。

    どこで作っても同じファイルになるようにするためです（CI は、作り直して差がないことを確かめます）。
    """
    return [f"-ffile-prefix-map={path}={name}" for path, name in places]


def _clang(here: Path) -> list[str]:
    """clang（ziglang の中のもの）を動かすコマンドの、共通の部分です。"""
    import ziglang  # fixtures のグループを入れたときだけあるので、使うときに読み込みます

    compiler: Path = Path(ziglang.__file__).parent
    return [sys.executable, "-m", "ziglang", "cc", *CLANG_FLAGS, *_hide_paths((here, "."), (compiler, "ziglang"))]


def build_firmware() -> None:
    """テスト用のファームウェアを、clang と（あれば）GCC でビルドします。"""
    here: Path = FIXTURES / "firmware"
    sources: list[str] = ["-Wl,--entry=Reset_Handler", "-T", "demo.ld", "demo.c", "lib/checksum.c"]
    _run([*_clang(here), *COMMON_FLAGS, *sources, "-o", "../demo-clang.elf"], cwd=here)

    armgcc: str | None = os.environ.get("ARMGCC_DIR")
    if armgcc is None:
        print("ARMGCC_DIR がないので、demo-gcc.elf は作り直しません")
        return
    root: Path = Path(armgcc).resolve()
    gcc: list[str] = [str(root / "bin" / "arm-none-eabi-gcc"), *GCC_FLAGS, *_hide_paths((here, "."), (root, "armgcc"))]
    _run([*gcc, *COMMON_FLAGS, *sources, "-o", "../demo-gcc.elf"], cwd=here)


def build_pack() -> None:
    """flash algorithm をビルドし、説明のファイルと一緒に zip（.pack）にします。"""
    here: Path = FIXTURES / "pack"
    with tempfile.TemporaryDirectory() as work:
        flm: Path = Path(work) / "SIM947.FLM"
        flags: list[str] = [flag for flag in COMMON_FLAGS if flag not in ("-g", "-O0")]
        script: list[str] = ["-Wl,--entry=Init", "-T", "flash_algo.ld", "flash_algo.c"]
        _run([*_clang(here), *flags, "-O1", *script, "-o", str(flm)], cwd=here)

        with zipfile.ZipFile(FIXTURES / PACK_NAME, "w") as pack:
            for name, source in (
                ("Sim.SIM947_DFP.pdsc", here / "Sim.SIM947_DFP.pdsc"),
                ("flash/SIM947.FLM", flm),
                ("svd/SIM947.svd", here / "SIM947.svd"),
            ):
                # どこで作っても同じファイルになるように、時刻を固定し、圧縮もしません
                # （圧縮の結果は、Python が使う zlib の版によって変わります）。
                info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_STORED
                info.external_attr = 0o644 << 16
                pack.writestr(info, source.read_bytes())


def main() -> None:
    build_firmware()
    build_pack()
    for path in sorted(FIXTURES.glob("*.*")):
        print(f"{path.name}: {path.stat().st_size} バイト")


if __name__ == "__main__":
    main()
