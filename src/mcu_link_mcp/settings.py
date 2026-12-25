"""起動するときに決める設定です（コマンドの引数から作ります。server.py の ``main``）。"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

#: MCU-Link の USB の ID（NXP の 1FC9 と、MCU-Link の 0143）です。
#: シリアルポートの名前（/dev/cu.usbmodem… や COM3）はパソコンやボードごとに違うので、ふつうは ID で探します。
MCU_LINK_USB_ID: str = "1FC9:0143"


@dataclass(frozen=True)
class Settings:
    """サーバーの設定です。"""

    #: pyOCD のターゲットの名前です（例：``mcxn947vdf``）。``None`` なら、プローブが名乗る名前から探します。
    target: str | None = None
    #: CMSIS-Pack（.pack）のパスです。チップのメモリの配置、フラッシュの書き方、周辺レジスタの説明が入っています。
    pack: Path | None = None
    #: ビルドしたファームウェアの ELF です。関数や変数の名前を使うときと、書き込むときに読みます。
    elf: Path | None = None
    #: 使うプローブの ID（の一部）です。プローブが 1 つだけなら要りません。
    probe: str | None = None
    #: ログを読むシリアルポートです。USB の ID（``1FC9:0143``）か、ポートの名前で指定します。
    serial_port: str = MCU_LINK_USB_ID
    #: シリアルポートの速さ（bps）です。ファームウェアの設定と合わせます。
    baud_rate: int = 115200
    #: プローブとチップのあいだの通信の速さ（Hz）です。``None`` なら pyOCD の既定（1 MHz）です。
    frequency: int | None = None
    #: フラッシュとメモリを書き換えるツールを使えるようにするかです。
    allow_write: bool = False
