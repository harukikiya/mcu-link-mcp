"""serial_log.py のテストです。疑似端末（conftest.py の Board）を、ボードのシリアルポートの代わりに使います。"""
from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from types import SimpleNamespace

import pytest
import serial

from mcu_link_mcp.errors import McuLinkError
from mcu_link_mcp.serial_log import MAX_LINE_BYTES, SerialLog

from .conftest import Board


@pytest.fixture
def log(board: Board) -> Iterator[SerialLog]:
    """もう集め始めているログです。"""
    log = SerialLog(board.port, 115200)
    log.start()
    yield log
    log.stop()


def texts(result: dict[str, object]) -> list[str]:
    """「番号 時刻 本文」から、本文だけを取り出します。"""
    lines = result["lines"]
    assert isinstance(lines, list)
    return [line.split(" ", 2)[2] for line in lines]


# -----------------------------------------------------------------------------
# 集める
# -----------------------------------------------------------------------------

def test_lines_are_numbered_and_read_once(board: Board, log: SerialLog) -> None:
    board.send("起動しました\r\n温度 25.0 ℃\r\n")
    first = log.read(limit=10, wait_seconds=2, until="温度")
    assert texts(first) == ["起動しました", "温度 25.0 ℃"]
    assert first["lines"][0].startswith("1 ")
    assert first["matched"] is True
    assert log.read(limit=10)["lines"] == []
    assert texts(log.read(limit=10, from_start=True)) == ["起動しました", "温度 25.0 ℃"]


def test_until_leaves_the_rest_for_the_next_read(board: Board, log: SerialLog) -> None:
    """見つかった行で止めて、そのあとの行は、次に読むときに返します。"""
    board.send("a\nb\nc\n")
    assert log.read(limit=10, wait_seconds=2, until="c")["matched"] is True
    board.send("d\ne\nf\n")
    time.sleep(0.3)
    assert texts(log.read(limit=10, wait_seconds=2, until="^e$")) == ["d", "e"]
    assert texts(log.read(limit=10)) == ["f"]


def test_until_that_never_comes(board: Board, log: SerialLog) -> None:
    board.send("a\n")
    result = log.read(limit=10, wait_seconds=0.3, until="起動しました")
    assert result["matched"] is False
    assert texts(result) == ["a"]


def test_wait_without_until_collects_everything(board: Board, log: SerialLog) -> None:
    timer = threading.Timer(0.1, board.send, ["あとから\n"])
    timer.start()
    board.send("はじめ\n")
    assert texts(log.read(limit=10, wait_seconds=0.5)) == ["はじめ", "あとから"]


def test_many_lines_are_cut_from_the_old_side(board: Board, log: SerialLog) -> None:
    board.send("".join(f"{number}\n" for number in range(20)))
    result = log.read(limit=3, wait_seconds=2, until="^19$")
    assert texts(result) == ["17", "18", "19"]
    assert "17 行" in result["omitted"]


def test_characters_split_between_packets(board: Board, log: SerialLog) -> None:
    """日本語の 1 文字（3 バイト）が 2 回に分かれて届いても、化けません。"""
    data = "温度\n".encode()
    board.send(data[:4])
    time.sleep(0.2)
    board.send(data[4:])
    assert texts(log.read(limit=10, wait_seconds=2, until=".")) == ["温度"]


def test_unfinished_line_is_shown(board: Board, log: SerialLog) -> None:
    """改行のないまま止まったとき（途中でフォールトしたときなど）も、そこまでの文字を見せます。"""
    board.send("half")
    result = log.read(limit=10, wait_seconds=0.3)
    assert result["lines"] == []
    assert result["unfinished_line"] == "half"


def test_noise_without_newlines_is_split(board: Board, log: SerialLog) -> None:
    """速さの設定が違って文字化けが続くときも、1 行が長くなりすぎないように区切ります。"""
    for _ in range(3):
        board.send(b"\xff" * 512)
        time.sleep(0.1)
    result = log.read(limit=10, wait_seconds=1, until=".")
    assert len(texts(result)[0]) == MAX_LINE_BYTES


def test_wrong_pattern(log: SerialLog) -> None:
    with pytest.raises(McuLinkError, match="正規表現"):
        log.read(limit=10, until="(")


# -----------------------------------------------------------------------------
# ポートの開け閉め
# -----------------------------------------------------------------------------

def test_port_is_exclusive_until_stopped(board: Board, log: SerialLog) -> None:
    """集めている間は、ほかのプログラムが同じポートを開けません。止めれば開けます。"""
    other = SerialLog(board.port, 115200)
    with pytest.raises(McuLinkError, match="make monitor"):
        other.start()
    log.stop()
    other.start()
    other.stop()


def test_lines_remain_after_stop(board: Board, log: SerialLog) -> None:
    board.send("a\n")
    assert log.read(limit=10, wait_seconds=2, until="a")["matched"] is True
    log.stop()
    assert log.status()["capturing"] is False
    assert texts(log.read(limit=10, from_start=True)) == ["a"]


def test_waiting_ends_when_stopped(log: SerialLog) -> None:
    """待っている間にポートを手放したら、残りの時間を待ち続けずに戻ります。"""
    threading.Timer(0.2, log.stop).start()
    started = time.monotonic()
    assert log.read(limit=10, wait_seconds=10, until="来ない行")["matched"] is False
    assert time.monotonic() - started < 5


def test_start_twice_opens_once(log: SerialLog) -> None:
    log.start()
    assert log.status()["capturing"] is True


def test_unplugged_port(board: Board, log: SerialLog) -> None:
    """USB が抜けたら、待つのをやめて知らせます。"""
    threading.Timer(0.2, board.unplug).start()
    started = time.monotonic()
    result = log.read(limit=10, wait_seconds=10, until="来ない行")
    assert "USB が抜けた" in result["error"]
    assert time.monotonic() - started < 5
    assert log.status()["capturing"] is False
    with pytest.raises(McuLinkError):
        log.start()


# -----------------------------------------------------------------------------
# ポートを探す
# -----------------------------------------------------------------------------

def port(device: str, vid: int | None = None, pid: int | None = None, serial_number: str | None = None) -> object:
    return SimpleNamespace(device=device, vid=vid, pid=pid, serial_number=serial_number)


def use_ports(monkeypatch: pytest.MonkeyPatch, *ports: object) -> list[str]:
    """パソコンにあるポートの一覧を差し替え、開こうとしたポートの名前を記録します。"""
    opened: list[str] = []

    def open_port(name: str, *_args: object, **_options: object) -> None:
        opened.append(name)
        raise serial.SerialException("テストでは開きません")

    monkeypatch.setattr("mcu_link_mcp.serial_log.list_ports.comports", lambda: list(ports))
    monkeypatch.setattr("mcu_link_mcp.serial_log.serial.Serial", open_port)
    return opened


def test_port_is_found_by_usb_id(monkeypatch: pytest.MonkeyPatch) -> None:
    opened = use_ports(monkeypatch, port("/dev/other", 0x0403, 0x6001), port("/dev/link", 0x1FC9, 0x0143))
    with pytest.raises(McuLinkError, match="開けませんでした"):
        SerialLog("1fc9:0143", 115200).start()
    assert opened == ["/dev/link"]


def test_port_of_the_same_board_is_chosen(monkeypatch: pytest.MonkeyPatch) -> None:
    """ボードが 2 枚あるときは、つないでいるプローブと同じ通し番号のポートを選びます。"""
    opened = use_ports(
        monkeypatch, port("/dev/a", 0x1FC9, 0x0143, "AAAA"), port("/dev/b", 0x1FC9, 0x0143, "BBBB"),
    )
    with pytest.raises(McuLinkError, match="/dev/a、/dev/b"):
        SerialLog("1FC9:0143", 115200).start()
    with pytest.raises(McuLinkError, match="開けませんでした"):
        SerialLog("1FC9:0143", 115200).start("BBBB")
    assert opened == ["/dev/b"]


def test_port_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    use_ports(monkeypatch)
    log = SerialLog("1FC9:0143", 115200)
    with pytest.raises(McuLinkError, match="見つかりません"):
        log.start()
    assert "見つかりません" in log.status()["port"]
