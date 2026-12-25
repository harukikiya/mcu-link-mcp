"""シミュレートしたチップにつないだ MCP サーバーを、コマンドとして起動します。

ボードがなくても、AI のアプリや MCP Inspector から、ツールの動きを試せます::

    uv run python -m tests.sim --allow-write

チップには、テスト用のファームウェア（tests/fixtures/demo-gcc.elf）が書き込んであります。
シリアルポートはないので、read_log だけは使えません。
"""
from __future__ import annotations

import sys
from pathlib import Path

from mcu_link_mcp.firmware import Firmware
from mcu_link_mcp.server import main

from .chip import SimChip
from .probe import SimProbe

FIXTURES: Path = Path(__file__).resolve().parent.parent / "fixtures"


class ReportingProbe(SimProbe):
    """手放されたときに、コアの様子を標準エラー出力に書くプローブです。

    サーバーが終わるときに、コアを動かしてから手放したかを、テストで確かめるためです。
    """

    def close(self) -> None:
        super().close()
        state: str = "停止中" if self.chip.halted else "動作中"
        print(f"プローブを手放しました（コアは{state}）", file=sys.stderr, flush=True)


def run() -> None:
    elf: Path = FIXTURES / "demo-gcc.elf"
    chip = SimChip()
    chip.load(Firmware(elf).segments)
    probe = ReportingProbe(chip)
    main(
        ["--elf", str(elf), "--pack", str(FIXTURES / "Sim.SIM947_DFP.1.0.0.pack"), *sys.argv[1:]],
        find_probes=lambda: [probe],
    )


if __name__ == "__main__":
    run()
