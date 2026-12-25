"""pyOCD を使って、デバッグプローブの先のチップを操作するモジュールです。

pyOCD は、CMSIS-DAP のプローブ（MCU-Link など）で Arm のマイコンをデバッグする Python のライブラリです。
ここでは、次の 3 つを pyOCD に足しています。

- 結果に、番地だけでなく関数の名前とソースの行を付ける（ELF と突き合わせる）
- 失敗したときに、理由と直し方が分かる文にする
- pyOCD の、知らないとはまる決まりごとを埋め合わせる（下の一覧）

pyOCD の決まりごと
------------------
- ``set_breakpoint`` は覚えるだけで、次に動かすときまで回路に書かない。動作中に置いても止まらないので、すぐに書かせる
- 止まっている番地にブレークポイントがあると、``resume`` してもすぐにまた止まる。1 命令だけ進めてから動かす
- NXP の pack のリセットの手順は、頼んでいなくてもコアを止め、ウォッチポイントの設定を消す。動かし直し、置き直す
- フラッシュの領域の外のデータは、警告だけで読み飛ばし、書いたあとの照合もしない。書く前と後に確かめる
- ターゲットの名前が見つからないと、pack の一覧（約 150 MB）をホームのフォルダに書く。先に名前を確かめて、書かせない

このモジュールは MCP に依存しません。
"""
from __future__ import annotations

import contextlib
import difflib
import functools
import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Concatenate, Literal, ParamSpec, TypeVar

import capstone
from pyocd.core import exceptions
from pyocd.core.helpers import ConnectHelper
from pyocd.core.session import Session
from pyocd.core.target import Target
from pyocd.coresight.cortex_m import CortexM
from pyocd.flash.file_programmer import FileProgrammer
from pyocd.probe.debug_probe import DebugProbe
from pyocd.target import TARGET, normalise_target_type_name
from pyocd.target.pack.pack_target import PackTargets

from mcu_link_mcp import peripherals
from mcu_link_mcp.errors import McuLinkError
from mcu_link_mcp.faults import FAULT_EXCEPTIONS, FAULT_REGISTERS, explain, summarize
from mcu_link_mcp.firmware import Firmware, parse_number, parse_symbol_offset
from mcu_link_mcp.settings import Settings
from mcu_link_mcp.unwind import Frame, exception_name, unwind
from mcu_link_mcp.values import CType, decode

#: つながっているプローブの一覧を返す関数です。テストでは、シミュレートしたプローブを返すものに替えます。
ProbeFinder = Callable[[], Sequence[DebugProbe]]

ConnectMode = Literal["attach", "halt", "under_reset"]
StepUnit = Literal["instruction", "line", "over"]
Access = Literal["read", "write", "read_write"]

#: ロックアップしたコアの PC の値です（Armv8-M のマニュアルで決まっています）。
LOCKUP_PC: int = 0xEFFF_FFFE

#: 1 回に読めるメモリの大きさ（バイト）の上限です。
MAX_READ_BYTES: int = 4096

#: ポインタの指す文字列を読む長さ（バイト）の上限です。
MAX_STRING_BYTES: int = 80

#: 行の単位で進めるときに、打ち切るまでの時間（秒）です（1 行の中でずっと回るループもあるためです）。
_STEP_TIMEOUT: float = 10.0

#: コアが止まるのを待つ時間（秒）です。
_HALT_TIMEOUT: float = 1.0

#: ELF とフラッシュを比べるときに、1 回に読む大きさ（バイト）です。
_COMPARE_BYTES: int = 1024

#: ELF とフラッシュを全部比べる大きさ（バイト）の上限です。これより大きいときは、とびとびに比べます。
#: 1 MHz の SWD だと、100 KB を読むのに 1 秒以上かかるためです。
_FULL_COMPARE_BYTES: int = 128 * 1024

#: 書き込みを断る場所です。ターゲットの名前の始まり → (始まり, 終わりの次, 理由)。
#: MCX N の IFR には、起動とデバッグの許可の設定（CFPA・CMPA）があり、書き間違えるとチップを元に戻せなくなります。
_PROTECTED: dict[str, tuple[tuple[int, int, str], ...]] = {
    "mcxn": (
        (0x0100_0000, 0x0200_0000, "起動とデバッグの設定（IFR の CFPA・CMPA）"),
        (0x1100_0000, 0x1200_0000, "起動とデバッグの設定（IFR の CFPA・CMPA）"),
    ),
}

_STATES: dict[Target.State, str] = {
    Target.State.RUNNING: "running", Target.State.HALTED: "halted", Target.State.SLEEPING: "sleeping",
    Target.State.LOCKUP: "lockup", Target.State.RESET: "reset",
}
#: 止まった理由の印（DFSR レジスタのビット）と、見せる名前です。1 命令ずつ進めているときにウォッチポイントに当たった、の
#: ように、印がいくつも立つことがあるので、詳しいものから順に見ます。
_HALT_REASONS: tuple[tuple[int, str], ...] = (
    (CortexM.DFSR_BKPT, "breakpoint"), (CortexM.DFSR_DWTTRAP, "watchpoint"), (CortexM.DFSR_VCATCH, "reset"),
    (CortexM.DFSR_EXTERNAL, "external"), (CortexM.DFSR_HALTED, "requested"),
)
_CONNECT_MODES: dict[str, str] = {"attach": "attach", "halt": "halt", "under_reset": "under-reset"}
_ACCESS: dict[str, Target.WatchpointType] = {
    "read": Target.WatchpointType.READ, "write": Target.WatchpointType.WRITE,
    "read_write": Target.WatchpointType.READ_WRITE,
}

log: logging.Logger = logging.getLogger("mcu-link-mcp")

P = ParamSpec("P")
R = TypeVar("R")


@dataclass
class StopPoint:
    """ブレークポイントかウォッチポイント 1 つです。"""

    number: int
    kind: Literal["breakpoint", "watchpoint"]
    #: 頼まれたときの書き方です（関数の名前、``exec.c:120``、変数の名前など）。
    location: str
    addresses: list[int]
    #: ウォッチポイントで見張る大きさ（バイト）と、読み書きの種類です。
    size: int = 0
    access: Access = "write"


@dataclass
class _FirmwareCache:
    """読み込んだ ELF と、フラッシュの中身と合っているかの結果です。"""

    firmware: Firmware
    #: フラッシュの中身と同じなら True です。まだ比べていなければ None です。
    matches: bool | None = None
    #: 違うときの、どこが違うかの説明です。
    difference: str = ""


def find_connected_probes() -> Sequence[DebugProbe]:
    """USB につながっているプローブを探します。"""
    return ConnectHelper.get_all_connected_probes(blocking=False)


def _locked(method: Callable[Concatenate[Debugger, P], R]) -> Callable[Concatenate[Debugger, P], R]:
    """1 度に 1 つの操作だけが動くようにします。

    MCP のツールは別々のスレッドで動くことがあり、AI が同時にいくつも呼ぶこともあります。
    プローブとのやり取りが混ざると壊れるので、鍵をかけて順番にします。
    """
    @functools.wraps(method)
    def wrapper(self: Debugger, /, *args: P.args, **kwargs: P.kwargs) -> R:
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper


class Debugger:
    """プローブ 1 つと、その先のコアを操作します。

    最初にコアが要る操作をしたときに、自動でつなぎます（動いているプログラムは止めません）。
    つないだままにして、``disconnect`` で手放します。
    """

    def __init__(self, settings: Settings, find_probes: ProbeFinder = find_connected_probes) -> None:
        self._settings: Settings = settings
        self._find_probes: ProbeFinder = find_probes
        self._lock = threading.RLock()
        self._session: Session | None = None
        self._stops: list[StopPoint] = []
        self._next_number: int = 1
        #: 最後に当たったウォッチポイントの番地です（当たった印は一度しか読めないので、覚えておきます）。
        self._watch_hit: set[int] = set()
        self._cache: _FirmwareCache | None = None

    # ------------------------------------------------------------------
    # つなぐ・手放す
    # ------------------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._session is not None

    @property
    def probe_id(self) -> str | None:
        """つないでいるプローブの ID です。"""
        session: Session | None = self._session
        return session.probe.unique_id if session is not None else None

    @_locked
    def list_probes(self) -> list[dict[str, Any]]:
        """USB につながっているプローブの一覧を返します。"""
        # つないでいる間は、USB を探し直しません。使用中のプローブを開き直して、通信を壊さないためです。
        probes: Sequence[DebugProbe] = (
            [self._session.probe] if self._session is not None else self._scan_probes()
        )
        return [_describe_probe(probe) for probe in probes]

    @_locked
    def connect(self, mode: ConnectMode = "attach") -> None:
        """プローブを開き、コアにつなぎます。もうつないでいれば、``mode`` に合わせて止めるだけです。

        Args:
            mode: ``attach`` は動いているまま、``halt`` は止めて、``under_reset`` はリセットをかけたままつなぎます。
        """
        if self._session is None:
            self._session = self._open_session(_CONNECT_MODES[mode])
            self._stops.clear()
            if self._cache is not None:
                self._cache.matches = None
        elif mode == "halt":
            self.halt()
        elif mode == "under_reset":
            raise McuLinkError("もうつないでいます。リセットをかけてつなぎ直すときは、先に disconnect してください。")

    @_locked
    def disconnect(self) -> None:
        """プローブを手放します。ブレークポイントを消し、止まっていたコアは動かします。"""
        self._close(self._session)
        self._session = None
        self._stops.clear()

    def _scan_probes(self) -> Sequence[DebugProbe]:
        try:
            return self._find_probes()
        except (exceptions.Error, OSError) as exc:
            raise McuLinkError(f"USB のプローブを探せませんでした：{exc}") from exc

    def _choose_probe(self) -> DebugProbe:
        probes: Sequence[DebugProbe] = self._scan_probes()
        wanted: str | None = self._settings.probe
        if wanted is not None:
            probes = [probe for probe in probes if wanted.lower() in probe.unique_id.lower()]
        if len(probes) == 1:
            return probes[0]
        if probes:
            names: str = "、".join(f"{probe.unique_id}（{probe.description}）" for probe in probes)
            raise McuLinkError(
                f"プローブが複数あります：{names}。サーバーの引数 --probe で、どれかを指定してください。"
            )
        which: str = f"ID に {wanted} を含むプローブ" if wanted is not None else "デバッグプローブ"
        raise McuLinkError(
            f"{which}が見つかりません。ボードの MCU-Link の USB 端子がパソコンにつながっているかと、"
            "ほかのプログラムが使っていないかを確かめてください。"
        )

    def _open_session(self, connect_mode: str, command: str | None = None) -> Session:
        """pyOCD のセッション（プローブとチップにつないだ状態）を作ります。"""
        probe: DebugProbe = self._choose_probe()
        options: dict[str, Any] = {
            "connect_mode": connect_mode,
            # ロックされたチップを、つなぐだけで勝手に全消去しないようにします（pyOCD の既定は「消して開ける」です）。
            "auto_unlock": False,
        }
        if self._settings.pack is not None:
            options["pack"] = str(self._settings.pack)
        if self._settings.frequency is not None:
            options["frequency"] = self._settings.frequency
        _MESSAGES.clear()
        session: Session | None = None
        try:
            options["target_override"] = self._resolve_target(probe)
            session = Session(probe, options=options, command=command)
            session.open()
        except (exceptions.Error, OSError) as exc:
            self._close(session)
            raise McuLinkError(
                f"チップにつなげませんでした：{exc}。{_MESSAGES.summary()}"
                "ボードの電源、ほかのプログラム（pyocd、IDE、make flash など）がプローブを使っていないか、"
                "--target と --pack の組み合わせを確かめてください。プログラムがデバッグの端子を使っているときは、"
                "connect の mode を under_reset にするとつながることがあります。"
            ) from exc
        return session

    def _resolve_target(self, probe: DebugProbe) -> str:
        """pyOCD のターゲットの名前を決めます。

        ここで名前を確かめるのは、知らない名前のまま pyOCD に渡すと、pyOCD がインストール済みの pack を探しに行き、
        pack の一覧をホームのフォルダに書くことがあるためです。
        """
        pack: Path | None = self._settings.pack
        if pack is not None:
            if not pack.is_file():
                raise McuLinkError(f"CMSIS-Pack がありません：{pack}。サーバーの引数 --pack を確かめてください。")
            try:
                PackTargets.populate_targets_from_pack(str(pack))
            except (exceptions.Error, OSError) as exc:
                raise McuLinkError(f"CMSIS-Pack を読めませんでした：{pack}（{exc}）。") from exc

        if self._settings.target is not None:
            name: str = normalise_target_type_name(self._settings.target)
            if name in TARGET:
                return name
            raise McuLinkError(f"ターゲット {name} を、pyOCD が知りません。{_suggest_targets(name)}")

        # プローブが名乗る名前は、pack の中の名前より少し長いことがあります
        # （FRDM-MCXN947 は mcxn947vdft と名乗り、pack の中の名前は mcxn947vdf です）。
        info = probe.associated_board_info
        reported: str = normalise_target_type_name(info.target) if info is not None and info.target else ""
        matched: list[str] = sorted((known for known in TARGET if reported.startswith(known)), key=len)
        if matched:
            return matched[-1]
        raise McuLinkError(
            f"チップの種類が分かりません（プローブの答え：{reported or 'なし'}）。"
            f"サーバーの引数 --target で指定してください。{_suggest_targets(reported)}"
        )

    def _close(self, session: Session | None) -> None:
        if session is None:
            return
        try:
            session.close()
        except (exceptions.Error, OSError) as exc:
            log.warning("セッションを閉じるときにエラーが起きました：%s", exc)

    # ------------------------------------------------------------------
    # 共通の道具
    # ------------------------------------------------------------------

    @_locked
    def _core(self) -> Any:
        """操作するコアを返します。つないでいなければ、動いているまま（attach）つなぎます。"""
        if self._session is None:
            self.connect()
        assert self._session is not None and self._session.target is not None
        return self._session.target.selected_core_or_raise

    @contextlib.contextmanager
    def _explain_errors(self, action: str) -> Iterator[None]:
        """pyOCD の失敗を、理由と直し方の分かる :class:`McuLinkError` に変えます。

        Args:
            action: 何をしていたかです。「メモリを読め」のように、「ませんでした」につながる形で書きます。
        """
        try:
            yield
        except exceptions.TransferFaultError as exc:
            where: str = f"0x{exc.fault_address:08x}" if exc.fault_address is not None else "指定の番地"
            raise McuLinkError(
                f"{action}ませんでした：{where} でバスのエラーが起きました。番地が正しいか、"
                "周辺回路ならクロックが入っているか（リセットが解除されているか）を確かめてください。"
            ) from exc
        except exceptions.CoreRegisterAccessError as exc:
            raise McuLinkError(f"{action}ませんでした：コアが止まっていません。先に halt してください。") from exc
        except (exceptions.ProbeError, OSError) as exc:
            # USB が抜けたときなどです。壊れたセッションを捨てて、次に呼ばれたときにつなぎ直せるようにします。
            self._close(self._session)
            self._session = None
            self._stops.clear()
            raise McuLinkError(
                f"{action}ませんでした：プローブとの通信が切れました（{exc}）。USB の接続を確かめてください。"
                "もう一度呼ぶと、つなぎ直します（ブレークポイントは消えています）。"
            ) from exc
        except exceptions.Error as exc:
            raise McuLinkError(
                f"{action}ませんでした：{exc}。{_MESSAGES.summary()}"
                "続くときは、disconnect してから connect し直してください。"
            ) from exc

    def _require_halted(self, core: Any, action: str) -> None:
        state: Target.State = core.get_state()
        if state != Target.State.HALTED:
            raise McuLinkError(
                f"{action}には、コアを止める必要があります（いまは {_STATES[state]}）。先に halt してください。"
            )

    def _read(self, address: int, size: int) -> bytes:
        """メモリを読みます（ELF や型の処理に渡す関数です）。"""
        with self._explain_errors("メモリを読め"):
            return bytes(self._core().read_memory_block8(address, size))

    # ------------------------------------------------------------------
    # ELF
    # ------------------------------------------------------------------

    def _load_firmware(self) -> _FirmwareCache:
        """設定の ELF を読みます。ビルドし直されていたら、読み直します。"""
        path: Path | None = self._settings.elf
        if path is None:
            raise McuLinkError(
                "ELF が指定されていません。関数や変数の名前を使うには、サーバーの引数 --elf が要ります。"
            )
        if not path.is_file():
            self._cache = None
            raise McuLinkError(f"ELF がありません：{path}。先にファームウェアをビルドしてください。")
        if self._cache is None or self._cache.firmware.modified != path.stat().st_mtime:
            self._cache = _FirmwareCache(Firmware(path))
        return self._cache

    @_locked
    def firmware(self) -> Firmware:
        """設定の ELF の情報を返します（つながなくても使えます）。"""
        return self._load_firmware().firmware

    def _firmware_or_none(self) -> Firmware | None:
        """ELF があれば返します。番地に名前を付けるときのように、なくても困らないところで使います。"""
        try:
            return self._load_firmware().firmware
        except McuLinkError:
            return None

    def _describe(self, address: int) -> dict[str, str]:
        firmware: Firmware | None = self._firmware_or_none()
        return firmware.describe(address) if firmware is not None else {"address": f"0x{address:08x}"}

    @_locked
    def firmware_warning(self) -> str | None:
        """ELF とフラッシュの中身が違うときに、警告の文を返します。

        違うまま使うと、変数の番地も行番号もずれて、それらしい間違った結果になります。気づきにくいので、
        ELF を使った結果には、この警告を添えます。比べるのは、つないだあとと書き込んだあとの 1 回だけです。
        """
        if self._session is None:
            return None
        try:
            cache: _FirmwareCache = self._load_firmware()
        except McuLinkError:
            return None
        if cache.matches is None:
            self._compare(cache)
        if cache.matches:
            return None
        return (
            f"フラッシュの中身が、ELF（{cache.firmware.path}）と違います（{cache.difference}）。"
            "関数や変数の番地がずれているかもしれません。"
            "この ELF を書き込むか、書き込んだときの ELF を --elf に指定してください。"
        )

    def _compare(self, cache: _FirmwareCache) -> None:
        """ELF の中身と、フラッシュの中身を比べます。"""
        total: int = sum(len(data) for _, data in cache.firmware.segments)
        stride: int = _COMPARE_BYTES * (1 + total // _FULL_COMPARE_BYTES)
        for address, data in cache.firmware.segments:
            for offset in range(0, len(data), stride):
                expected: bytes = data[offset:offset + _COMPARE_BYTES]
                try:
                    actual: bytes = self._read(address + offset, len(expected))
                except McuLinkError:
                    cache.matches, cache.difference = False, f"0x{address + offset:08x} を読めません"
                    return
                if actual != expected:
                    place: int = address + offset + _first_difference(actual, expected)
                    cache.matches, cache.difference = False, f"0x{place:08x} から違います"
                    return
        cache.matches = True

    # ------------------------------------------------------------------
    # 様子
    # ------------------------------------------------------------------

    @_locked
    def status(self) -> dict[str, Any]:
        """つなぎ方、コアの様子、ブレークポイント、ELF の状態を返します（つながっていなくても呼べます）。"""
        result: dict[str, Any] = {"connected": self.connected}
        if self._session is not None:
            result["probe"] = _describe_probe(self._session.probe)
            result["target"] = self._session.board.target_type
            result["core"] = self.core_state()
            result["breakpoints"] = [self._present_stop(stop) for stop in self._stops]
        else:
            result["target"] = self._settings.target or "（プローブから自動で決めます）"
        result["firmware"] = self._firmware_status()
        return result

    def _firmware_status(self) -> dict[str, Any]:
        path: Path | None = self._settings.elf
        if path is None:
            return {"elf": None, "note": "--elf がないので、関数や変数の名前は使えません"}
        if not path.is_file():
            return {"elf": str(path), "note": "まだありません（ビルドしてください）"}
        built: str = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        result: dict[str, Any] = {"elf": str(path), "built": built}
        if self._session is not None:
            warning: str | None = self.firmware_warning()
            result["matches_flash"] = warning is None
        return result

    @_locked
    def core_state(self) -> dict[str, Any]:
        """コアが動いているか、止まっているならどこで、なぜ止まったかを返します。"""
        with self._explain_errors("コアの様子を読め"):
            core: Any = self._core()
            state: Target.State = core.get_state()
            result: dict[str, Any] = {"state": _STATES[state]}
            if state != Target.State.HALTED:
                return result
            result["reason"] = _halt_reason(core)
            pc: int = core.read_core_register("pc")
            result.update(self._describe(pc))
            if pc == LOCKUP_PC:
                result["note"] = (
                    "ロックアップしています（フォールトの処理の中で、またフォールトが起きました）。"
                    "動かし直すには reset を使ってください。"
                )
            exception: int = core.read_core_register("ipsr")
            if exception:
                result["exception"] = exception_name(exception, self._interrupt_names())
            hit: list[int] = self._stops_hit(core)
            if hit:
                result["hit"] = hit
            return result

    def _stops_hit(self, core: Any) -> list[int]:
        """止まった原因のブレークポイントかウォッチポイントの番号を返します（止まっているときだけ呼びます）。"""
        reason: str = _halt_reason(core)
        if reason == "breakpoint":
            pc: int = core.read_core_register("pc")
            return [stop.number for stop in self._stops if stop.kind == "breakpoint" and pc in stop.addresses]
        if reason == "watchpoint" and core.dwt is not None:
            # DWT（見張る回路）の FUNCTION レジスタの 24 番目のビットが「当たった」印です。読むと消えます。
            matched: set[int] = {
                watch.addr for watch in core.dwt.get_watchpoints()
                if core.read32(watch.comp_register_addr + core.dwt.DWT_FUNCTION_OFFSET) >> 24 & 1
            }
            self._watch_hit = matched or self._watch_hit
            return [
                stop.number for stop in self._stops
                if stop.kind == "watchpoint" and self._watch_hit & set(stop.addresses)
            ]
        return []

    def _interrupt_names(self) -> dict[int, str]:
        """割り込みの番号と名前の対応です（pack の SVD から）。"""
        assert self._session is not None and self._session.target is not None
        return self._session.target.irq_table

    # ------------------------------------------------------------------
    # 止める・動かす
    # ------------------------------------------------------------------

    @_locked
    def halt(self) -> None:
        """コアを止めます。"""
        with self._explain_errors("コアを止められ"):
            core: Any = self._core()
            core.halt()
            deadline: float = time.monotonic() + _HALT_TIMEOUT
            while core.get_state() != Target.State.HALTED:
                if time.monotonic() > deadline:
                    raise McuLinkError(
                        f"コアが {_HALT_TIMEOUT:.0f} 秒たっても止まりません（{_STATES[core.get_state()]}）。"
                        "reset を試してください。"
                    )
                time.sleep(0.005)

    @_locked
    def resume(self) -> None:
        """止まっているコアを動かします。"""
        with self._explain_errors("コアを動かせ"):
            core: Any = self._core()
            if core.get_state() != Target.State.HALTED:
                return
            if self._leave_stop_point(core) and _halt_reason(core) == "watchpoint":
                return  # 越えるための 1 命令で、見張っている変数に触りました。止まったままにします
            core.resume()

    def _leave_stop_point(self, core: Any) -> bool:
        """止まっている番地にブレークポイントか BKPT 命令があれば、そこを越えます。

        越えないと、動かしてもすぐに同じ場所でまた止まります。

        Returns:
            1 命令進めたら True です。
        """
        pc: int = core.read_core_register("pc")
        if core.find_breakpoint(pc) is not None:
            # 1 命令だけ、ブレークポイントを外して進めます。
            core.remove_breakpoint(pc)
            core.step()
            core.set_breakpoint(pc, Target.BreakpointType.HW)
            core.bp_manager.flush()
            return True
        return bool(core.skip_breakpoint_instruction())

    @_locked
    def step(self, unit: StepUnit = "line", count: int = 1) -> None:
        """少しだけ進めます。

        Args:
            unit: ``instruction`` は 1 命令、``line`` はソースの 1 行（関数を呼ぶ行では、呼んだ関数の中に入ります）、
                ``over`` は 1 行（呼んだ関数は最後まで動かして、戻ったところで止まります）です。
            count: 何回進めるかです。
        """
        with self._explain_errors("進められ"):
            core: Any = self._core()
            self._require_halted(core, "進める")
            for _ in range(count):
                if unit == "instruction":
                    self._step_instruction(core)
                elif not self._step_line(core, over=unit == "over"):
                    return  # ブレークポイントなどで止まったので、残りの回数は進めません

    def _step_instruction(self, core: Any) -> None:
        if not self._leave_stop_point(core):
            core.step()

    def _step_line(self, core: Any, *, over: bool) -> bool:
        """別の行に移るまで進めます。途中でブレークポイントなどに当たったら False を返します。"""
        firmware: Firmware = self._load_firmware().firmware
        pc: int = core.read_core_register("pc")
        start = firmware.row_at(pc)
        function = firmware.function_at(pc)
        if start is None or function is None:
            raise McuLinkError("止まっている場所の行番号が分かりません。unit を instruction にしてください。")
        deadline: float = time.monotonic() + _STEP_TIMEOUT
        while True:
            self._step_instruction(core)
            if _halt_reason(core) in ("breakpoint", "watchpoint"):
                return False
            pc = core.read_core_register("pc")
            current = firmware.function_at(pc)
            back: int = core.read_core_register("lr") & ~1
            if current is not None and current != function and pc == current.address \
                    and firmware.function_at(back) == function:
                # 関数を呼びました。中に入るなら、引数の準備が終わった場所で止めます。
                if not over and firmware.row_at(pc) is not None:
                    body: int = firmware.body_start(current)
                    return body == pc or self._run_to(core, body, deadline)
                # 入らないとき（over のときと、行番号のない関数）は、戻ってくるところまで動かします。
                if not self._run_to(core, back, deadline):
                    return False
                pc, current = back, function
            row = firmware.row_at(pc)
            moved: bool = row is not None and (row.file, row.line) != (start.file, start.line)
            # 行の途中に移っただけのとき（関数から戻った直後など）は、その行の区切りまで進めます。
            if moved and row is not None and (row.start == pc or current != function):
                return core.find_breakpoint(pc) is None
            if time.monotonic() > deadline:
                raise McuLinkError(
                    f"{start.file}:{start.line} から {_STEP_TIMEOUT:.0f} 秒たっても次の行に移りません"
                    "（その行の中で回っているようです）。"
                    "次に止めたい場所にブレークポイントを置いて、resume してください。"
                )

    def _run_to(self, core: Any, address: int, deadline: float) -> bool:
        """番地まで動かします。先にほかの場所で止まったら False を返します。"""
        temporary: bool = core.find_breakpoint(address) is None
        if temporary and not core.set_breakpoint(address, Target.BreakpointType.HW):
            raise McuLinkError(
                "ブレークポイントの空きがないので、進められません。"
                "使っていないものを remove_breakpoint で消してください。"
            )
        try:
            core.resume()
            while core.get_state() != Target.State.HALTED:
                if time.monotonic() > deadline:
                    core.halt()
                    raise McuLinkError(
                        "呼んだ関数が戻ってこないので、途中で止めました。いまの場所は status で確かめてください。"
                    )
                time.sleep(0.002)
        finally:
            if temporary:
                core.remove_breakpoint(address)
                core.bp_manager.flush()
        return core.read_core_register("pc") == address

    @_locked
    def reset(self, halt: bool = False) -> None:
        """チップをリセットします。

        Args:
            halt: True なら、プログラムの最初（リセットの関数）で止めます。False なら、そのまま動かします。
        """
        with self._explain_errors("リセットでき"):
            core: Any = self._core()
            target: Any = self._session.target if self._session is not None else core
            # 前に止まった理由の印は、リセットしても残ります。消しておかないと、次に止まった理由と混ざります。
            core.clear_debug_cause_bits()
            # ブレークポイントなどが置いてあれば、最初で止めて、置き直してから動かします。動いている間に置き直すと、
            # 起動してすぐの場所を通り過ぎてしまうためです。
            if halt or self._stops:
                target.reset_and_halt()
            else:
                target.reset()
            self._restore_stops(core)
            stopped: bool = core.get_state() == Target.State.HALTED
            if halt and not stopped:
                raise McuLinkError("リセットしましたが、最初で止められませんでした。halt で止めてください。")
            if stopped and not halt:
                core.resume()  # pack の手順によっては、頼んでいなくても止まっています

    def wait_for_halt(self, seconds: float) -> bool:
        """コアが止まるのを待ちます。待っている間も、ほかの操作（halt など）を受け付けます。

        Returns:
            止まったら True、時間切れなら False です。
        """
        self._core()
        session: Session | None = self._session
        deadline: float = time.monotonic() + seconds
        while not self._is_stopped(session):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
        return True

    @_locked
    def _is_stopped(self, session: Session | None) -> bool:
        if self._session is not session:
            # ここでつなぎ直すと、手放したはずのプローブを、また使ってしまいます。
            raise McuLinkError("待っている間に接続が切れたので、待つのをやめました（disconnect が呼ばれたようです）。")
        with self._explain_errors("コアの様子を読め"):
            return self._core().get_state() in (Target.State.HALTED, Target.State.LOCKUP)

    # ------------------------------------------------------------------
    # ブレークポイントとウォッチポイント
    # ------------------------------------------------------------------

    @_locked
    def set_breakpoint(self, location: str) -> dict[str, Any]:
        """コードの場所にブレークポイントを置きます。動いているときに置いても、すぐに効きます。"""
        core: Any = self._core()
        number: int | None = parse_number(location)
        addresses: list[int] = (
            [number & ~1] if number is not None else self._load_firmware().firmware.resolve_code(location)
        )
        known: StopPoint | None = next(
            (stop for stop in self._stops if stop.kind == "breakpoint" and stop.addresses == addresses), None,
        )
        if known is not None:
            return self._present_stop(known)
        with self._explain_errors("ブレークポイントを置け"):
            placed: list[int] = []
            for address in addresses:
                if not core.set_breakpoint(address, Target.BreakpointType.HW):
                    for done in placed:
                        core.remove_breakpoint(done)
                    raise McuLinkError(
                        "ブレークポイントの空きがありません"
                        f"（このコアで同時に使えるのは {len(core.fpb.hw_breakpoints)} 個です）。"
                        "使っていないものを remove_breakpoint で消してください。"
                    )
                placed.append(address)
            # pyOCD は次に動かすときまで回路に書かないので、動作中でも効くように、すぐに書かせます。
            core.bp_manager.flush()
        stop = StopPoint(self._take_number(), "breakpoint", location.strip(), addresses)
        self._stops.append(stop)
        return self._present_stop(stop)

    @_locked
    def set_watchpoint(self, location: str, access: Access = "write", size: int | None = None) -> dict[str, Any]:
        """変数か番地を見張り、読み書きされたら止まるようにします。

        Args:
            location: 変数の式か、番地です。
            access: 止まるきっかけです（``write``・``read``・``read_write``）。
            size: 見張る大きさ（1・2・4 バイト）です。変数なら、省略すると変数の大きさにします。
        """
        core: Any = self._core()
        address, ctype = self._resolve_place(location)
        length: int = size or (ctype.size if ctype is not None else 4)
        if length not in (1, 2, 4) or address % length:
            raise McuLinkError(
                f"{location}（0x{address:08x}、{length} バイト）は見張れません。見張れるのは、大きさの倍数の番地にある "
                "1・2・4 バイトです。構造体や配列なら、メンバーや要素を 1 つ指定してください。"
            )
        known: StopPoint | None = next(
            (stop for stop in self._stops if (stop.addresses, stop.size, stop.access) == ([address], length, access)),
            None,
        )
        if known is not None:
            return self._present_stop(known)
        with self._explain_errors("ウォッチポイントを置け"):
            if not core.set_watchpoint(address, length, _ACCESS[access]):
                raise McuLinkError(
                    "ウォッチポイントの空きがありません"
                    f"（このコアで同時に使えるのは {core.dwt.watchpoint_count} 個です）。"
                    "使っていないものを remove_breakpoint で消してください。"
                )
        stop = StopPoint(self._take_number(), "watchpoint", location.strip(), [address], length, access)
        self._stops.append(stop)
        return self._present_stop(stop)

    @_locked
    def remove_stop(self, number: int | None = None) -> list[int]:
        """ブレークポイントかウォッチポイントを消します。``None`` なら全部消します。

        Returns:
            消したものの番号です。
        """
        doomed: list[StopPoint] = [stop for stop in self._stops if number in (None, stop.number)]
        if number is not None and not doomed:
            known: str = "、".join(str(stop.number) for stop in self._stops) or "なし"
            raise McuLinkError(f"{number} 番はありません（いまあるもの：{known}）。")
        if doomed:
            self._stops = [stop for stop in self._stops if stop not in doomed]
            with self._explain_errors("ブレークポイントを消せ"):
                core: Any = self._core()
                for stop in doomed:
                    self._erase_stop(core, stop)
                for stop in self._stops:
                    self._place_stop(core, stop)  # 同じ番地を使っているものが残っていれば、置き直します
                core.bp_manager.flush()
        return [stop.number for stop in doomed]

    def _place_stop(self, core: Any, stop: StopPoint) -> None:
        for address in stop.addresses:
            if stop.kind == "watchpoint":
                core.set_watchpoint(address, stop.size, _ACCESS[stop.access])
            else:
                core.set_breakpoint(address, Target.BreakpointType.HW)

    def _erase_stop(self, core: Any, stop: StopPoint) -> None:
        for address in stop.addresses:
            if stop.kind == "watchpoint":
                core.remove_watchpoint(address, stop.size, _ACCESS[stop.access])
            else:
                core.remove_breakpoint(address)

    def _restore_stops(self, core: Any) -> None:
        """リセットのあとで、ブレークポイントとウォッチポイントを置き直します。

        pack のリセットの手順が、見張る回路を自分の仕事に使って、設定を消してしまうことがあるためです。
        一度すべて外してから置き直すのは、pyOCD が「もう置いてある」と思い込んで、書き直さないのを避けるためです。
        """
        for stop in self._stops:
            self._erase_stop(core, stop)
        core.bp_manager.flush()
        for stop in self._stops:
            self._place_stop(core, stop)
        if core.fpb is not None:
            core.fpb.enabled = False  # 次に置くときに、ブレークポイントの回路を必ず有効にし直させます
        core.bp_manager.flush()

    def _take_number(self) -> int:
        self._next_number += 1
        return self._next_number - 1

    def _present_stop(self, stop: StopPoint) -> dict[str, Any]:
        result: dict[str, Any] = {"number": stop.number, "kind": stop.kind, "location": stop.location}
        if stop.kind == "watchpoint":
            return {**result, "address": f"0x{stop.addresses[0]:08x}", "size": stop.size, "access": stop.access}
        places: list[dict[str, str]] = [self._describe(address) for address in stop.addresses]
        return {**result, **places[0]} if len(places) == 1 else {**result, "places": places}

    # ------------------------------------------------------------------
    # 読む
    # ------------------------------------------------------------------

    def _resolve_place(self, text: str) -> tuple[int, CType | None]:
        """番地の書き方（番地、名前、名前+位置、変数の式）を、番地と（分かれば）型に変えます。"""
        number: int | None = parse_number(text)
        if number is not None:
            return number, None
        firmware: Firmware = self._load_firmware().firmware
        parsed: tuple[str, int] | None = parse_symbol_offset(text)
        if parsed is not None:
            name, offset = parsed
            for function in firmware.functions:
                if function.name == name:
                    return function.address + offset, None
            if offset:
                return firmware.resolve_data(name, self._read)[0] + offset, None
        return firmware.resolve_data(text, self._read)

    @_locked
    def read_memory(self, location: str, count: int, width: Literal[1, 2, 4]) -> dict[str, Any]:
        """メモリを読み、16 進数の並びにします。

        Args:
            location: 番地か、名前です。
            count: 読む個数です（``width`` バイトを 1 個と数えます）。
            width: 1 個の大きさです。周辺レジスタは、ふつう 4 バイトずつ読みます。
        """
        if count * width > MAX_READ_BYTES:
            raise McuLinkError(
                f"一度に読めるのは {MAX_READ_BYTES} バイトまでです（頼まれた大きさは {count * width} バイト）。"
            )
        address, _ = self._resolve_place(location)
        if address % width:
            raise McuLinkError(f"0x{address:08x} は {width} の倍数ではないので、{width} バイトずつは読めません。")
        self._refuse_side_effects(address, count * width)
        with self._explain_errors("メモリを読め"):
            core: Any = self._core()
            # 頼まれた大きさのまま読みます。周辺レジスタには、4 バイトでしか読めないものがあるためです。
            if width == 4:
                values: list[int] = list(core.read_memory_block32(address, count))
            elif width == 2:
                values = [core.read16(address + 2 * index) for index in range(count)]
            else:
                values = list(core.read_memory_block8(address, count))
        per_row: int = 16 // width
        rows: list[str] = []
        for start in range(0, count, per_row):
            piece: list[int] = values[start:start + per_row]
            text: bytes = b"".join(value.to_bytes(width, "little") for value in piece)
            shown: str = "".join(chr(byte) if 0x20 <= byte < 0x7F else "." for byte in text)
            numbers: str = " ".join(f"{value:0{2 * width}x}" for value in piece)
            rows.append(f"0x{address + start * width:08x}: {numbers}  |{shown}|")
        return {**self._name_data(address), "width": width, "rows": rows}

    def _refuse_side_effects(self, address: int, size: int) -> None:
        """読むと中身が変わる周辺レジスタが範囲に入っていれば、断ります。"""
        core: Any = self._core()
        region = core.memory_map.get_region_for_address(address)
        if region is not None and (region.is_ram or region.is_flash):
            return  # ふつうのメモリなので、読んでも何も変わりません（SVD の読み込みも待ちません）
        assert self._session is not None and self._session.target is not None
        device: Any = self._session.target.svd_device
        name: str | None = peripherals.side_effect_register(device, address, size) if device is not None else None
        if name is not None:
            raise McuLinkError(
                f"この範囲には、読むと中身が変わるレジスタ（{name}）があるので、読みませんでした。"
                "read_peripheral で、必要なレジスタだけを名前で読んでください。"
            )

    def _name_data(self, address: int) -> dict[str, str]:
        firmware: Firmware | None = self._firmware_or_none()
        name: str | None = firmware.name_of(address) if firmware is not None else None
        return {"address": f"0x{address:08x}", **({"name": name} if name else {})}

    @_locked
    def read_variable(self, expression: str) -> dict[str, Any]:
        """変数を、C の型に沿って読みます。動いているままでも読めます。"""
        firmware: Firmware = self._load_firmware().firmware
        address, ctype = firmware.resolve_data(expression, self._read)
        if ctype.size > MAX_READ_BYTES:
            raise McuLinkError(
                f"{expression} は大きすぎます（{ctype.size} バイト。一度に読めるのは {MAX_READ_BYTES} バイトまで）。"
                "要素（s_buffer[0] など）を指定するか、read_memory で一部を読んでください。"
            )
        self._refuse_side_effects(address, ctype.size)  # ポインタをたどると、周辺レジスタに着くこともあります
        value: Any = decode(ctype, self._read(address, ctype.size), self._describe_pointer)
        return {"name": expression.strip(), "type": ctype.name, "address": f"0x{address:08x}", "value": value}

    def _describe_pointer(self, address: int, ctype: CType) -> str | None:
        """ポインタの指す先を説明します。文字列なら中身、ほかは関数や変数の名前です。"""
        if ctype.target is not None and ctype.target().kind == "char":
            text: bytes | None = self._read_string(address)
            return f'"{text.decode("utf-8", errors="replace")}"' if text is not None else "読めない番地"
        firmware: Firmware | None = self._firmware_or_none()
        return firmware.name_of(address) if firmware is not None else None

    def _read_string(self, address: int) -> bytes | None:
        """終わりの 0 までの文字列を読みます。読めない番地なら ``None`` です。"""
        text: bytes = b""
        while len(text) < MAX_STRING_BYTES and b"\0" not in text:
            place: int = address + len(text)
            try:
                # 16 バイトの区切りまでずつ読みます。メモリの終わりの近くにある文字列で、はみ出して失敗しないためです。
                text += self._read(place, 16 - place % 16)
            except McuLinkError:
                return text or None
        return text.split(b"\0")[0][:MAX_STRING_BYTES]

    @_locked
    def read_registers(self) -> dict[str, Any]:
        """コアのレジスタを読みます（止まっているときだけ）。"""
        with self._explain_errors("レジスタを読め"):
            core: Any = self._core()
            self._require_halted(core, "レジスタを読む")
            names: list[str] = [f"r{index}" for index in range(13)] + ["sp", "lr", "pc", "xpsr", "msp", "psp"]
            values: list[int] = core.read_core_registers_raw(names)
            result: dict[str, Any] = {name: f"0x{value:08x}" for name, value in zip(names, values, strict=True)}
            for name in ("control", "primask", "basepri", "faultmask"):
                result[name] = core.read_core_register(name)
        # xPSR の上の 5 ビットは計算の結果の印（大文字なら 1）、下の 9 ビットはいまの例外の番号です。
        xpsr: int = values[names.index("xpsr")]
        flags: str = "".join(
            flag if xpsr >> bit & 1 else flag.lower() for flag, bit in zip("NZCVQ", (31, 30, 29, 28, 27), strict=True)
        )
        exception: int = xpsr & 0x1FF
        inside: str = exception_name(exception, self._interrupt_names()) if exception else "割り込みの外"
        result["xpsr"] += f"（{flags}、{inside}）"
        for name in ("pc", "lr"):
            place: dict[str, str] = self._describe(values[names.index(name)] & ~1)
            if "function" in place:
                result[name] += f"（{'、'.join(place[key] for key in ('function', 'source') if key in place)}）"
        return result

    def _frames(self) -> tuple[list[Frame], str | None]:
        """いまの場所から main までの呼び出しをたどります。"""
        firmware: Firmware = self._load_firmware().firmware
        with self._explain_errors("呼び出し元をたどれ"):
            core: Any = self._core()
            self._require_halted(core, "呼び出し元をたどる")
            names: list[str] = [f"r{index}" for index in range(13)] + ["sp", "lr", "pc"]
            registers: dict[int, int] = dict(enumerate(core.read_core_registers_raw(names)))
            xpsr, psp = core.read_core_registers_raw(["xpsr", "psp"])
        return unwind(firmware, registers, xpsr, psp, self._read)

    @_locked
    def backtrace(self, include_locals: bool = False) -> dict[str, Any]:
        """止まっている場所から main までの、関数の呼び出しを返します。"""
        frames, stopped = self._frames()
        result: dict[str, Any] = {
            "frames": [self._present_frame(index, frame, include_locals) for index, frame in enumerate(frames)],
        }
        if stopped is not None:
            result["stopped_because"] = stopped
        return result

    def _present_frame(self, index: int, frame: Frame, include_locals: bool) -> dict[str, Any]:
        firmware: Firmware = self._load_firmware().firmware
        place: dict[str, str] = firmware.describe(frame.lookup)
        result: dict[str, Any] = {"frame": index, **place, "address": f"0x{frame.pc:08x}"}
        if "function" in place:
            result["function"] = place["function"].split("+")[0]
        if frame.interrupted_by is not None:
            result["interrupted_by"] = exception_name(frame.interrupted_by, self._interrupt_names())
        if include_locals:
            result["locals"] = self._read_locals(firmware, frame)
        return result

    def _read_locals(self, firmware: Firmware, frame: Frame) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for item in firmware.locals_at(frame.lookup, frame.registers, frame.cfa):
            if isinstance(item, str):
                values[item] = "（最適化のため、読めません）"
                continue
            name, address, ctype = item
            try:
                data: bytes = self._read(address, min(ctype.size, MAX_READ_BYTES))
                values[name] = decode(ctype, data, self._describe_pointer)
            except McuLinkError as exc:
                values[name] = f"（読めません：{exc}）"
        return values

    @_locked
    def diagnose_fault(self) -> dict[str, Any]:
        """フォールト（HardFault など）の種類と、原因の場所を調べます。"""
        with self._explain_errors("フォールトのレジスタを読め"):
            core: Any = self._core()
            values: dict[str, int] = {}
            for name, address in FAULT_REGISTERS.items():
                with contextlib.suppress(exceptions.TransferFaultError):
                    values[name] = core.read32(address)
            halted: bool = core.get_state() == Target.State.HALTED
        result: dict[str, Any] = explain(values)
        if not result["causes"]:
            result["summary"] = "フォールトの印はありません。"
        elif not halted:
            result["summary"] = (
                "フォールトの印があります。原因の場所を調べるには、halt してから、もう一度呼んでください。"
            )
        if not halted or self._firmware_or_none() is None:
            return result

        frames, _ = self._frames()
        origin: Frame | None = next((frame for frame in frames if frame.interrupted_by in FAULT_EXCEPTIONS), None)
        if origin is None:
            if result["causes"]:
                result["summary"] = (
                    "フォールトの印はありますが、いまはフォールトの処理の中ではありません"
                    "（前に起きたものの印が残っているようです）。"
                )
            return result
        place: dict[str, Any] = self._present_frame(0, origin, include_locals=True)
        del place["frame"]
        place["instruction"] = self._disassemble(origin.pc)
        place["registers"] = {
            {13: "sp", 14: "lr", 15: "pc"}.get(number, f"r{number}"): f"0x{value:08x}"
            for number, value in sorted(origin.registers.items())
        }
        where: str = f"{place.get('function', '関数の外')}（{place.get('source') or place['address']}）"
        result["summary"] = summarize(values, place["interrupted_by"], where)
        result["origin"] = place
        return result

    def _disassemble(self, address: int) -> str:
        """1 命令を、アセンブリの書き方にします。"""
        mode: int = capstone.CS_MODE_THUMB | capstone.CS_MODE_MCLASS | capstone.CS_MODE_V8
        engine = capstone.Cs(capstone.CS_ARCH_ARM, mode)
        try:
            code: bytes = self._read(address, 4)
        except McuLinkError:
            return "（読めません）"
        for instruction in engine.disasm(code, address, 1):
            return f"{instruction.mnemonic} {instruction.op_str}".strip()
        return "（命令ではありません）"

    @_locked
    def list_peripherals(self, text: str | None = None) -> dict[str, Any]:
        """周辺回路の一覧を返します。"""
        return peripherals.list_peripherals(self._svd_device(), text)

    @_locked
    def read_peripheral(
        self, name: str, registers: list[str] | None = None, allow_side_effects: bool = False,
    ) -> dict[str, Any]:
        """周辺回路のレジスタを読みます。``registers`` を省略すると、レジスタの一覧だけを返します（値は読みません）。"""
        peripheral: Any = peripherals.find_peripheral(self._svd_device(), name)
        if not registers:
            return peripherals.list_registers(peripheral)
        with self._explain_errors(f"{peripheral.name} のレジスタを読め"):
            return peripherals.read_registers(
                peripheral, registers, self._core().read_memory, allow_side_effects,
            )

    def _svd_device(self) -> Any:
        """pack の SVD（周辺レジスタの説明）を返します。"""
        self._core()
        assert self._session is not None and self._session.target is not None
        device: Any = self._session.target.svd_device
        if device is None:
            raise McuLinkError(
                "周辺レジスタの説明（SVD）がありません。"
                "サーバーの引数 --pack で、チップの CMSIS-Pack を指定してください。"
            )
        return device

    # ------------------------------------------------------------------
    # 書く
    # ------------------------------------------------------------------

    @_locked
    def write_memory(self, location: str, values: Sequence[int], width: Literal[1, 2, 4]) -> dict[str, Any]:
        """RAM を書き換えます。

        Args:
            location: 番地か、変数の名前です。
            values: 書く値です（``width`` バイトずつ）。
            width: 1 個の大きさです。

        Returns:
            書く前の値と、書いたあとに読み直した値です（元に戻せるように、前の値も返します）。
        """
        address, _ = self._resolve_place(location)
        if address % width:
            raise McuLinkError(f"0x{address:08x} は {width} の倍数ではないので、{width} バイトずつは書けません。")
        limit: int = 1 << 8 * width
        for value in values:
            if not -(limit // 2) <= value < limit:
                raise McuLinkError(f"{value} は {width} バイトに入りません。")
        data: bytes = b"".join((value % limit).to_bytes(width, "little") for value in values)
        with self._explain_errors("メモリを書け"):
            core: Any = self._core()
            region = core.memory_map.get_region_for_address(address)
            if region is None or not region.is_ram or not region.contains_range(start=address, length=len(data)):
                raise McuLinkError(
                    f"0x{address:08x} から {len(data)} バイトは、RAM の中ではありません。"
                    "このツールで書けるのは RAM だけです"
                    "（フラッシュは flash で書きます。周辺レジスタへの書き込みには対応していません）。"
                )
            before: bytes = bytes(core.read_memory_block8(address, len(data)))
            if width == 4:
                core.write_memory_block32(
                    address, [int.from_bytes(data[i:i + 4], "little") for i in range(0, len(data), 4)],
                )
            else:
                for index in range(len(values)):
                    piece: int = int.from_bytes(data[index * width:(index + 1) * width], "little")
                    core.write_memory(address + index * width, piece, 8 * width)
            after: bytes = bytes(core.read_memory_block8(address, len(data)))

        def split(raw: bytes) -> list[str]:
            return [f"0x{int.from_bytes(raw[i:i + width], 'little'):0{2 * width}x}" for i in range(0, len(raw), width)]

        return {**self._name_data(address), "before": split(before), "after": split(after)}

    @_locked
    def flash(self, elf: Path | None = None) -> dict[str, Any]:
        """ELF をフラッシュに書き込み、照合して、リセットして動かします。

        書き込みは、pyOCD の ``pyocd flash`` コマンドと同じ手順で行います（専用のセッションを開き、
        リセットして止めてから書きます）。それまでつないでいたら、書いたあとにつなぎ直します。

        Args:
            elf: 書き込む ELF です。省略すると、設定の ELF です。
        """
        path: Path | None = elf or self._settings.elf
        if path is None:
            raise McuLinkError(
                "書き込む ELF が指定されていません。引数の elf か、サーバーの引数 --elf で指定してください。"
            )
        firmware = Firmware(path)
        was_connected: bool = self.connected
        self.disconnect()

        started: float = time.monotonic()
        session: Session = self._open_session("halt", command="load")
        try:
            target: Any = session.target
            self._check_flashable(session, firmware)
            with self._explain_flash_errors():
                target.reset_and_halt()
                # 何もしない関数を渡して、進み具合の表示を止めます（渡さないと、pyOCD が標準出力に書きます）。
                programmer = FileProgrammer(session, progress=lambda _amount: None, chip_erase="sector")
                programmer.program(str(path), file_format="elf")
                # リセットしてから照合します。書き込みの前に読んだ値が、チップの中のキャッシュに
                # 残っていることがあるためです。
                target.reset_and_halt()
                self._verify(target, firmware)
                target.reset()
        finally:
            # 閉じるときに、pyOCD がコアを動かします（pack の手順で止まっていても、ここで動き出します）。
            self._close(session)
        if self._cache is not None:
            self._cache.matches = None
        if was_connected:
            self.connect()
        return {
            "elf": str(path),
            "bytes": sum(len(data) for _, data in firmware.segments),
            "segments": [f"0x{address:08x}（{len(data)} バイト）" for address, data in firmware.segments],
            "verified": True,
            "seconds": round(time.monotonic() - started, 1),
        }

    def _check_flashable(self, session: Session, firmware: Firmware) -> None:
        """書き込む場所が、すべてフラッシュの中で、書いてよい場所かを確かめます。"""
        name: str = session.board.target_type
        protected: list[tuple[int, int, str]] = [
            area for prefix, areas in _PROTECTED.items() if name.startswith(prefix) for area in areas
        ]
        if not firmware.segments:
            raise McuLinkError(f"{firmware.path} には、書き込む内容がありません。")
        for address, data in firmware.segments:
            last: int = address + len(data) - 1
            for start, end, reason in protected:
                if address < end and last >= start:
                    raise McuLinkError(
                        f"0x{address:08x}〜0x{last:08x} は、{reason}に重なるので書き込みません。"
                        "書き間違えると、チップを元に戻せなくなることがあります。"
                    )
            region = session.target.memory_map.get_region_for_address(address)
            if region is None or not region.is_flash or not region.contains_range(start=address, length=len(data)):
                raise McuLinkError(
                    f"0x{address:08x}〜0x{last:08x} は、{name} のフラッシュの中ではないので、書き込みませんでした"
                    "（フラッシュは変えていません）。"
                    "ELF がこのチップ用か、--target と --pack が合っているかを確かめてください。"
                )

    @contextlib.contextmanager
    def _explain_flash_errors(self) -> Iterator[None]:
        try:
            yield
        except (exceptions.Error, OSError) as exc:
            raise McuLinkError(
                f"書き込みに失敗しました：{exc}。{_MESSAGES.summary()}"
                "フラッシュが途中まで書き換わっているかもしれません。もう一度 flash を試してください。"
            ) from exc

    def _verify(self, target: Any, firmware: Firmware) -> None:
        """書いたあとに読み直して、ELF と同じかを確かめます。"""
        for address, data in firmware.segments:
            actual: bytes = bytes(target.read_memory_block8(address, len(data)))
            if actual != data:
                index: int = _first_difference(actual, data)
                raise McuLinkError(
                    f"書いたあとの照合が合いません（0x{address + index:08x}：書いた値 0x{data[index]:02x}、"
                    f"読んだ値 0x{actual[index]:02x}）。もう一度 flash を試してください。"
                )


# -----------------------------------------------------------------------------
# 小さな道具
# -----------------------------------------------------------------------------

class _RecentMessages(logging.Handler):
    """pyOCD の最近の警告とエラーを覚えておきます。

    pyOCD は、失敗の本当の理由をログに書いて、例外には短い文だけを入れることがあります。
    AI はログ（標準エラー出力）を見られないので、エラーの文に添えられるようにします。
    """

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self._recent: deque[str] = deque(maxlen=5)
        logging.getLogger("pyocd").addHandler(self)

    def emit(self, record: logging.LogRecord) -> None:
        self._recent.append(record.getMessage())

    def clear(self) -> None:
        self._recent.clear()

    def summary(self) -> str:
        """エラーの文に添える形にします。何もなければ空の文字列です。"""
        return f"pyOCD のログ：{' / '.join(self._recent)}。" if self._recent else ""


#: pyOCD のログは 1 本なので、覚えておくものも 1 つだけにします。
_MESSAGES = _RecentMessages()


def _halt_reason(core: Any) -> str:
    """コアが止まった理由を返します。pyOCD は、動かすたびにこの印を消すので、いつも最後に止まった理由です。"""
    marks: int = core.read32(CortexM.DFSR)
    return next((name for bit, name in _HALT_REASONS if marks & bit), "unknown")


def _first_difference(actual: bytes, expected: bytes) -> int:
    """長さの同じ 2 つの並びで、最初に違う位置を返します（どこかが違うときだけ呼びます）。"""
    return next(index for index in range(len(expected)) if actual[index] != expected[index])


def _describe_probe(probe: DebugProbe) -> dict[str, Any]:
    result: dict[str, Any] = {"id": probe.unique_id, "name": probe.description}
    try:
        info = probe.associated_board_info
    except (exceptions.Error, OSError):
        return {**result, "note": "開けません（ほかのプログラムが使っているかもしれません）"}
    if info is not None:
        result["board"] = " ".join(part for part in (info.vendor, info.name) if part)
        if info.target:
            result["chip"] = info.target
    return result


def _suggest_targets(name: str) -> str:
    """似た名前のターゲットを、エラーの文に添える形で返します。"""
    near: list[str] = difflib.get_close_matches(name, TARGET, n=5)
    if near:
        return f"似た名前：{', '.join(near)}。"
    return "NXP の MCX N のように pyOCD に入っていないチップは、--pack で CMSIS-Pack を渡すと使えます。"
