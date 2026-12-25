"""テストで共通に使う部品（fixture）です。

シミュレートしたチップ（tests/sim/）に、テスト用のファームウェア（tests/fixtures/demo-*.elf）を書き込んだ状態を作り、
本物の pyOCD でつなぎます。ELF は GCC と clang の 2 つがあり、``elf`` を使うテストは、両方で繰り返します。
デバッグ情報の書き方がコンパイラによって違うので、片方だけでは見落とすためです。
"""
from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcu_link_mcp.debugger import Debugger
from mcu_link_mcp.firmware import Firmware
from mcu_link_mcp.settings import Settings

from .sim.chip import SimChip
from .sim.probe import SimProbe

FIXTURES: Path = Path(__file__).parent / "fixtures"
PACK: Path = FIXTURES / "Sim.SIM947_DFP.1.0.0.pack"


def line_of(marker: str, file: str = "demo.c") -> int:
    """テスト用のファームウェアの原稿の中で、目印のコメントがある行の番号を返します。

    行番号をテストに直に書くと、原稿を直すたびにテストも直すことになるので、目印で探します。
    """
    lines: list[str] = (FIXTURES / "firmware" / file).read_text(encoding="utf-8").splitlines()
    return next(number for number, line in enumerate(lines, 1) if f"/* {marker} */" in line)


class Board:
    """疑似端末（pty）で作った、ボードのシリアルポートの代わりです。

    疑似端末は、片方に書いた文字がもう片方から読める、一組の仮のポートです。本物の pyserial で開けるので、
    ポートの開け閉めや取り合いも、本物に近い形で確かめられます。
    """

    def __init__(self) -> None:
        pty = pytest.importorskip("pty", reason="疑似端末のない OS（Windows）では動かしません")
        # ボードの側（書くほう）と、パソコンの側（読むほう）です。
        self._ends: list[int] = list(pty.openpty())
        self.port: str = os.ttyname(self._ends[1])

    def send(self, data: str | bytes) -> None:
        os.write(self._ends[0], data.encode() if isinstance(data, str) else data)

    def unplug(self) -> None:
        """USB の線が抜けたことにします。もう抜けていれば、何もしません。"""
        ends, self._ends = self._ends, []  # 先に空にします（別のスレッドから呼ばれても、2 回閉じないように）
        for end in ends:
            os.close(end)


@pytest.fixture
def board() -> Iterator[Board]:
    board = Board()
    yield board
    board.unplug()


@pytest.fixture
def anyio_backend() -> str:
    """非同期のテストは、asyncio だけで動かします。"""
    return "asyncio"


@pytest.fixture(params=["gcc", "clang"])
def elf(request: pytest.FixtureRequest) -> Path:
    """テスト用のファームウェアの ELF です。"""
    return FIXTURES / f"demo-{request.param}.elf"


@pytest.fixture
def firmware(elf: Path) -> Firmware:
    return Firmware(elf)


@pytest.fixture
def chip(firmware: Firmware) -> SimChip:
    """テスト用のファームウェアを書き込んだチップです。"""
    chip = SimChip()
    chip.load(firmware.segments)
    return chip


@pytest.fixture
def probe(chip: SimChip) -> SimProbe:
    return SimProbe(chip)


@pytest.fixture
def make_debugger(
    probe: SimProbe, elf: Path, monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[..., Debugger]]:
    """設定を変えた Debugger を作る関数です。作ったものは、テストの終わりに手放します。"""
    made: list[Debugger] = []
    # Debugger が待つ（sleep）あいだに、本当に待つ代わりに、チップの時間を進めます。テストを速くするためです。
    clock = SimpleNamespace(monotonic=time.monotonic, sleep=lambda _seconds: probe.chip.run(500))
    monkeypatch.setattr("mcu_link_mcp.debugger.time", clock)

    def make(probes: list[SimProbe] | None = None, **settings: object) -> Debugger:
        options: dict[str, object] = {"pack": PACK, "elf": elf, **settings}
        debugger = Debugger(Settings(**options), lambda: [probe] if probes is None else probes)  # type: ignore[arg-type]
        made.append(debugger)
        return debugger

    yield make
    for debugger in made:
        debugger.disconnect()


@pytest.fixture
def debugger(make_debugger: Callable[..., Debugger]) -> Debugger:
    """ふつうの設定の Debugger です（まだつないでいません）。"""
    return make_debugger()
