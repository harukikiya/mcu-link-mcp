"""シミュレートしたデバッグプローブです。

本物の MCU-Link は、USB で受け取った命令を SWD の信号に変えて、チップのデバッグの入り口（DP と AP）に届けます。
ここでは、pyOCD の ``DebugProbe``（プローブのドライバの決まり）を実装して、信号の代わりに
:class:`tests.sim.chip.SimChip` を直に読み書きします。

- **DP（Debug Port）**：チップのデバッグの入り口です。電源を入れる、エラーの印を消す、などを受け持ちます
- **AP（Access Port）**：DP の奥にある窓口です。MCXN947 と同じく 3 つ用意しています

  - 0 番：コア 0 のメモリを読み書きする窓口（MEM-AP）
  - 1 番：コア 1 の窓口。コア 1 は止まっているので、使えません（pyOCD は、警告を出して読み飛ばします）
  - 2 番：NXP のデバッグメールボックス（メモリの窓口ではありません）
"""
from __future__ import annotations

from collections.abc import Callable, Sequence

from pyocd.board.board_ids import BoardInfo
from pyocd.core import exceptions
from pyocd.probe.debug_probe import DebugProbe

from .chip import BusFault, SimChip

#: DP の ID です（MCXN947 と同じ値）。
DPIDR: int = 0x6BA02477

#: AP の番号ごとの ID です。
AP_IDR: dict[int, int] = {0: 0x84770001, 1: 0x84770001, 2: 0x002A0000}

#: ROM テーブルの場所です（下の 2 ビットは「ある」という印）。
ROM_TABLE_BASE: int = 0xE00FE003


class SimProbe(DebugProbe):
    """:class:`SimChip` につながったデバッグプローブです。"""

    def __init__(self, chip: SimChip, unique_id: str = "SIM0001") -> None:
        super().__init__()
        self.chip: SimChip = chip
        self._unique_id: str = unique_id
        self._is_open: bool = False
        self._protocol: DebugProbe.Protocol | None = None
        self._ctrl_stat: int = 0
        self._csw: int = 0
        self._tar: int = 0
        #: True にすると、ほかのプログラムがプローブを使っていることにします（開けません）。
        self.busy: bool = False
        #: True にすると、USB の線が抜けたことにします（何をしても失敗します）。
        self.unplugged: bool = False

    # -- プローブの情報 ------------------------------------------------------------------

    @property
    def vendor_name(self) -> str:
        return "Sim"

    @property
    def product_name(self) -> str:
        return "MCU-LINK SIMULATED CMSIS-DAP"

    @property
    def supported_wire_protocols(self) -> Sequence[DebugProbe.Protocol]:
        return [DebugProbe.Protocol.DEFAULT, DebugProbe.Protocol.SWD]

    @property
    def unique_id(self) -> str:
        return self._unique_id

    @property
    def wire_protocol(self) -> DebugProbe.Protocol | None:
        return self._protocol

    @property
    def is_open(self) -> bool:
        return self._is_open

    @property
    def capabilities(self) -> set[DebugProbe.Capability]:
        return {self.Capability.SWJ_SEQUENCE, self.Capability.BANKED_DP_REGISTERS, self.Capability.APv2_ADDRESSES}

    @property
    def associated_board_info(self) -> BoardInfo:
        self._check_available()  # 本物も、プローブを一度開いて、名前を聞きます
        # 本物の FRDM-MCXN947 も、pack の中の名前（mcxn947vdf）より 1 文字長い名前（mcxn947vdft）を名乗ります。
        return BoardInfo(name="FRDM-SIM947", target="sim947vdft", vendor="Sim")

    # -- 開く、つなぐ、リセットする --------------------------------------------------------

    def open(self) -> None:
        self._check_available()
        self._is_open = True

    def close(self) -> None:
        self._is_open = False

    def connect(self, protocol: DebugProbe.Protocol | None = None) -> None:
        self._check_usb()
        self._protocol = DebugProbe.Protocol.SWD

    def disconnect(self) -> None:
        self._protocol = None

    def set_clock(self, frequency: float) -> None:
        self._check_usb()

    def reset(self) -> None:
        self._check_usb()
        self.chip.reset()

    def assert_reset(self, asserted: bool) -> None:
        if not asserted:
            self.chip.reset()

    def is_reset_asserted(self) -> bool:
        return False

    def _check_usb(self) -> None:
        if self.unplugged:
            raise exceptions.ProbeDisconnected("USB device was disconnected")

    def _check_available(self) -> None:
        self._check_usb()
        if self.busy:
            raise exceptions.ProbeError("probe is already in use")

    # -- DP ----------------------------------------------------------------------------

    def read_dp(self, addr: int, now: bool = True) -> int | Callable[[], int]:
        self._check_usb()
        value: int = {0x0: DPIDR, 0x4: self._ctrl_stat}.get(addr, 0)
        return value if now else lambda: value

    def write_dp(self, addr: int, data: int) -> None:
        self._check_usb()
        if addr == 0x4:
            # 電源を入れる頼み（REQ）に、すぐに「入れた」（ACK）と答えます。
            self._ctrl_stat = data | (data & 0x5000_0000) << 1

    # -- AP ----------------------------------------------------------------------------

    def read_ap(self, addr: int, now: bool = True) -> int | Callable[[], int]:
        self._check_usb()
        value: int = self._read_ap(addr >> 24, addr & 0xFC)
        return value if now else lambda: value

    def write_ap(self, addr: int, data: int) -> None:
        self._check_usb()
        if addr >> 24 != 0:
            return
        register: int = addr & 0xFC
        if register == 0x00:
            self._csw = data
        elif register == 0x04:
            self._tar = data
        elif register == 0x0C:
            self._write_memory(data)

    def read_ap_multiple(self, addr: int, count: int = 1, now: bool = True) -> list[int] | Callable[[], list[int]]:
        self._check_usb()
        values: list[int] = [self._read_ap(addr >> 24, addr & 0xFC) for _ in range(count)]
        return values if now else lambda: values

    def write_ap_multiple(self, addr: int, values: Sequence[int]) -> None:
        for value in values:
            self.write_ap(addr, value)

    def _read_ap(self, index: int, register: int) -> int:
        if register == 0xFC:
            return AP_IDR.get(index, 0)
        if index == 1:
            return 0xE00F_E003 if register == 0xF8 else 0  # CSW の「使える」の印が 0 です
        if index != 0:
            return 0
        if register == 0x00:
            return self._csw | 0x0080_0040  # 「使える」の印を足します
        if register == 0x04:
            return self._tar
        if register == 0x0C:
            return self._read_memory()
        return ROM_TABLE_BASE if register == 0xF8 else 0

    # -- メモリの窓口（MEM-AP） ------------------------------------------------------------

    def _access(self) -> tuple[int, int, int]:
        """読み書きする番地、大きさ、データの置き場所（ビット）を返し、番地を次に進めます。"""
        address: int = self._tar
        size: int = 1 << (self._csw & 7)
        if self._csw & 0x30:
            self._tar += size
        return address, size, 8 * (address & 3)

    def _read_memory(self) -> int:
        address, size, shift = self._access()
        try:
            return self.chip.debug_read(address, size) << shift
        except BusFault:
            raise exceptions.TransferFaultError(address) from None

    def _write_memory(self, data: int) -> None:
        address, size, shift = self._access()
        try:
            self.chip.debug_write(address, size, data >> shift & ((1 << 8 * size) - 1))
        except BusFault:
            raise exceptions.TransferFaultError(address) from None
