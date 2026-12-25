"""ファームウェアが UART に出すログを、シリアルポートから集めるモジュールです。

VCOM とは
---------
MCU-Link は、デバッグの通信のほかに、パソコンからシリアルポートに見える USB の口（VCOM）を持っています。
ボードの上でマイコンの UART がここにつながっているので、ファームウェアのログをパソコンで読めます。

集め方
------
裏のスレッドがポートを読み続け、行ごとに番号を付けて覚えておきます。こうすると、AI がほかの操作
（リセットやブレークポイント）をしているあいだに出たログも、あとから読めます。

ポートは 1 つのプログラムだけが使えるようにして開きます。2 つのプログラムが同時に読むと、文字が半分ずつに
分かれてしまい、どちらのログも壊れるためです。
"""
from __future__ import annotations

import logging
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import serial
from serial.tools import list_ports

from mcu_link_mcp.errors import McuLinkError

#: 覚えておく行の数です。古いものから捨てます。
MAX_LINES: int = 5000

#: 改行がないまま文字が続くときに、1 行として区切る長さ（バイト）です。
MAX_LINE_BYTES: int = 1024

#: 1 回の読み取りで、文字が来るのを待つ時間（秒）です。
_READ_TIMEOUT: float = 0.1

log: logging.Logger = logging.getLogger("mcu-link-mcp")

#: USB の ID（``1FC9:0143``）の形です。
_USB_ID = re.compile(r"[0-9A-Fa-f]{4}:[0-9A-Fa-f]{4}")


@dataclass(frozen=True)
class LogLine:
    """ログの 1 行です。"""

    #: 集め始めてからの通し番号（1 から）です。
    number: int
    #: 受け取った時刻です。
    time: str
    text: str


def find_ports(wanted: str) -> list[Any]:
    """USB の ID かポートの名前に当てはまるシリアルポートを探します。"""
    ports: list[Any] = sorted(list_ports.comports(), key=lambda port: port.device)
    if _USB_ID.fullmatch(wanted):
        vendor, product = (int(part, 16) for part in wanted.split(":"))
        return [port for port in ports if (port.vid, port.pid) == (vendor, product)]
    return [port for port in ports if port.device == wanted]


class SerialLog:
    """シリアルポートのログを、裏で集め続けます。"""

    def __init__(self, port: str, baud_rate: int) -> None:
        """まだポートは開きません。

        Args:
            port: USB の ID（``1FC9:0143``）か、ポートの名前（``/dev/cu.usbmodem…``、``COM3``）です。
            baud_rate: 速さ（bps）です。
        """
        self._wanted: str = port
        self._baud_rate: int = baud_rate
        self._serial: serial.Serial | None = None
        self._thread: threading.Thread | None = None
        # ツールは別々のスレッドで動くことがあるので、ポートを 2 回開かないように、開け閉めに鍵をかけます。
        self._open_close = threading.Lock()
        # ここから下は、裏のスレッドと共有します。触るときは _changed を取ります。
        self._changed = threading.Condition()
        self._lines: deque[LogLine] = deque(maxlen=MAX_LINES)
        self._partial: bytes = b""
        self._count: int = 0
        self._read_until: int = 0
        self._failure: str | None = None

    @property
    def running(self) -> bool:
        return self._serial is not None

    def start(self, probe_id: str | None = None) -> None:
        """ポートを開いて、集め始めます。もう集めていれば、何もしません。

        Args:
            probe_id: つないでいるプローブの ID です。ボードが何枚もあるときに、同じボードのポートを選ぶのに使います。

        Raises:
            McuLinkError: ポートがないか、ほかのプログラムが使っているときです。
        """
        with self._open_close:
            if self._serial is not None:
                return
            name: str = self._choose_port(probe_id)
            try:
                # exclusive：ほかのプログラムが同じポートを開けないようにします（使われていれば、ここで失敗します）。
                port = serial.Serial(name, self._baud_rate, timeout=_READ_TIMEOUT, exclusive=True)
            except (serial.SerialException, OSError) as exc:
                raise McuLinkError(
                    f"シリアルポート {name} を開けませんでした（{exc}）。"
                    "ほかのプログラム（make monitor などのターミナル）が使っていれば、閉じてください。"
                ) from exc
            with self._changed:
                self._failure = None
                self._partial = b""
            self._serial = port
            self._thread = threading.Thread(target=self._collect, args=(port,), name="serial-log", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """ポートを手放します。集めた行は残ります。"""
        with self._open_close:
            port, self._serial = self._serial, None
            with self._changed:
                self._changed.notify_all()  # read で待っているスレッドを起こします（もう新しい行は来ません）
            if self._thread is not None:
                self._thread.join()  # 読む時間切れ（_READ_TIMEOUT）ごとに様子を見ているので、すぐに終わります
                self._thread = None
            if port is not None:
                port.close()

    def status(self) -> dict[str, Any]:
        """集めているかと、使っているポートを返します。"""
        port: serial.Serial | None = self._serial
        result: dict[str, Any] = {
            "capturing": port is not None, "baud_rate": self._baud_rate, "lines": self._count,
        }
        if port is not None:
            result["port"] = port.port
        else:
            found: list[Any] = find_ports(self._wanted)
            result["port"] = found[0].device if found else f"見つかりません（{self._wanted}）"
        if self._failure is not None:
            result["error"] = self._failure
        return result

    def read(self, *, limit: int, wait_seconds: float = 0.0, until: str | None = None,
             from_start: bool = False) -> dict[str, Any]:
        """まだ読んでいない行を返します。

        集めるのが途中で止まったら（``stop`` が呼ばれたか、USB が抜けたら）、待つのをやめて、届いた行までを返します。

        Args:
            limit: 返す行の数の上限です。多いときは、新しいほうを返します。
            wait_seconds: 待つ時間（秒）です。``until`` があれば、当てはまる行が来たところで待つのをやめます。
                なければ、この時間のあいだに届いた行をすべて集めます。
            until: 待つ行の正規表現です。
            from_start: True なら、読んだことのある行も含めて、覚えている行をすべて対象にします。

        Returns:
            行の一覧（``lines``）と、``until`` があるときは、見つかったか（``matched``）です。
        """
        try:
            pattern: re.Pattern[str] | None = re.compile(until) if until is not None else None
        except re.error as exc:
            raise McuLinkError(f"until の正規表現が正しくありません：{until}（{exc}）。") from exc
        deadline: float = time.monotonic() + wait_seconds
        with self._changed:
            begin: int = 0 if from_start else self._read_until
            while True:
                lines: list[LogLine] = [line for line in self._lines if line.number > begin]
                hit: LogLine | None = next((line for line in lines if pattern and pattern.search(line.text)), None)
                remaining: float = deadline - time.monotonic()
                if hit is not None or remaining <= 0 or not self.running:
                    break
                self._changed.wait(remaining)
            if hit is not None:
                lines = [line for line in lines if line.number <= hit.number]
            if lines:
                self._read_until = max(self._read_until, lines[-1].number)
            partial: str = _decode(self._partial)
            failure: str | None = self._failure
        shown: list[LogLine] = lines[-limit:]
        result: dict[str, Any] = {"lines": [f"{line.number} {line.time} {line.text}" for line in shown]}
        if len(shown) < len(lines):
            result["omitted"] = f"古いほうの {len(lines) - len(shown)} 行は省きました"
        if pattern is not None:
            result["matched"] = hit is not None
        if partial and hit is None:
            result["unfinished_line"] = partial
        if failure is not None:
            result["error"] = failure
        return result

    # ------------------------------------------------------------------
    # 裏のスレッド
    # ------------------------------------------------------------------

    def _choose_port(self, probe_id: str | None) -> str:
        found: list[Any] = find_ports(self._wanted)
        if not found and not _USB_ID.fullmatch(self._wanted):
            return self._wanted  # 一覧に出ないポート（疑似端末など）でも、名前を指定されたら開いてみます
        # プローブとシリアルポートは同じ USB 機器なので、ボードが何枚もあっても、通し番号が同じものを選べます。
        same_board: list[Any] = [port for port in found if probe_id and port.serial_number == probe_id]
        candidates: list[Any] = same_board or found
        if len(candidates) == 1:
            return candidates[0].device
        if candidates:
            names: str = "、".join(port.device for port in candidates)
            raise McuLinkError(
                f"シリアルポートが複数あります：{names}。サーバーの引数 --serial-port で、どれかを指定してください。"
            )
        raise McuLinkError(
            f"シリアルポートが見つかりません（{self._wanted}）。"
            "ボードの MCU-Link の USB 端子がつながっているかを確かめてください。"
        )

    def _collect(self, port: serial.Serial) -> None:
        """ポートを読み続けて、行に分けます。``stop`` が呼ばれるか、ポートが使えなくなるまで続けます。"""
        while self._serial is port:
            try:
                data: bytes = port.read(max(1, port.in_waiting))
            except (serial.SerialException, OSError) as exc:
                log.warning("シリアルポートを読めなくなりました：%s", exc)
                port.close()
                with self._changed:
                    self._failure = f"シリアルポートを読めなくなりました（USB が抜けたのかもしれません）：{exc}"
                    self._serial = None
                    self._changed.notify_all()
                return
            if data:
                self._append(data)

    def _append(self, data: bytes) -> None:
        with self._changed:
            pieces: list[bytes] = (self._partial + data).split(b"\n")
            self._partial = pieces.pop()
            while len(self._partial) > MAX_LINE_BYTES:
                pieces.append(self._partial[:MAX_LINE_BYTES])
                self._partial = self._partial[MAX_LINE_BYTES:]
            now: str = datetime.now().strftime("%H:%M:%S.%f")[:-3]
            for piece in pieces:
                self._count += 1
                # 行がそろってから文字に直します。日本語は 1 文字が 3 バイトなので、途中で切ると読めなくなるためです。
                self._lines.append(LogLine(self._count, now, _decode(piece)))
            if pieces:
                self._changed.notify_all()


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace").rstrip("\r")
