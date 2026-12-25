"""シミュレートしたチップです（Cortex-M33 のコア 1 つと、フラッシュ、RAM、デバッグの回路）。

なぜ作るか
----------
ボードがなくても、本物の pyOCD を動かしてテストするためです。pyOCD の関数を偽物に差し替えるテストでは、
呼び方の間違いや、pyOCD の決まりごと（動作中に置いたブレークポイントは、次に動かすまで回路に書かれない、など）の
見落としに気づけません。そこで、偽物にするのはチップのほうだけにして、その上の pyOCD と MCP サーバーは本物を使います。

しくみ
------
- 命令は、CPU エミュレータの Unicorn が 1 つずつ動かします（テスト用のファームウェア demo-*.elf が本当に動きます）
- コアを止める、レジスタを読む、ブレークポイントで止まる、といったデバッグの回路は、Arm のマニュアルにある
  レジスタの動き（DHCSR、DCRSR、FPB、DWT など）を、このファイルで再現します
- 時間は「デバッガが 1 回やり取りするたびに、決まった数の命令を進める」という形で進みます

本物との違い（テストで確かめられないこと）
------------------------------------------
割り込みは SysTick だけ、フォールトは HardFault だけです。クロックや電源、書き込みにかかる時間、USB の途切れ、
NXP の pack の実際の手順は再現していません。これらは実機で確かめます（docs/hardware_check.md）。
"""
from __future__ import annotations

import struct

import unicorn
from unicorn import arm_const as arm

#: デバッガが 1 回やり取りするたびに進める命令の数です。
INSTRUCTIONS_PER_ACCESS: int = 20

FLASH_START: int = 0x0000_0000
FLASH_SIZE: int = 0x0004_0000
SECTOR_SIZE: int = 0x2000
RAM_START: int = 0x2000_0000
RAM_SIZE: int = 0x0001_0000
PERIPHERAL_START: int = 0x4000_0000
PERIPHERAL_SIZE: int = 0x0010_0000
PPB_START: int = 0xE000_0000
PPB_SIZE: int = 0x0010_0000

#: シミュレートしたフラッシュの制御回路（tests/fixtures/pack/flash_algo.c が使います）です。
FLASH_CONTROLLER: int = 0x4004_3000

#: CAN0 の番地です。ESR1 は、読むだけでエラーの印が消えます。
CAN0: int = 0x400D_4000
CAN0_ESR1: int = CAN0 + 0x20
CAN0_ESR1_CLEARED_BY_READ: int = 1 << 13

# デバッグの回路のレジスタです。
AIRCR = 0xE000ED0C
CFSR = 0xE000ED28
HFSR = 0xE000ED2C
DFSR = 0xE000ED30
BFAR = 0xE000ED38
DHCSR = 0xE000EDF0
DCRSR = 0xE000EDF4
DCRDR = 0xE000EDF8
DEMCR = 0xE000EDFC
SYST_CSR = 0xE000E010
SYST_RVR = 0xE000E014
SYST_CVR = 0xE000E018
ICSR = 0xE000ED04
VTOR = 0xE000ED08
FP_CTRL = 0xE0002000
FP_COMP0 = 0xE0002008
DWT_COMP0 = 0xE0001020

#: 4 個のウォッチポイントの設定（FUNCTION）のレジスタと、「当たった」の印です。
WATCH_FUNCTIONS: tuple[int, ...] = tuple(DWT_COMP0 + 16 * index + 8 for index in range(4))
WATCH_MATCHED: int = 1 << 24

DFSR_HALTED, DFSR_BKPT, DFSR_DWTTRAP, DFSR_VCATCH = 1, 2, 4, 8

#: ロックアップしたコアの PC の値です。
LOCKUP_PC = 0xEFFFFFFE

#: 読むだけのレジスタ（部品の ID と、コアの機能の一覧）です。
READ_ONLY: dict[int, int] = {
    0xE000ED00: 0x410FD214,  # CPUID：Cortex-M33 r0p4
    0xE000ED44: 0x00000210,  # ID_PFR1：TrustZone あり
    0xE000ED90: 0x00000800,  # MPU_TYPE：8 領域
    0xE000E004: 0x00000004,  # ICTR
    0xE000EF40: 0x10110021,  # MVFR0：単精度の FPU あり
    0xE000EF44: 0x11000011,  # MVFR1
    0xE000EF48: 0x00000040,  # MVFR2
    0xE000EE08: 0x00010000,  # DSCSR：いまは Secure の状態
}

#: DCRSR で選ぶ番号と、Unicorn のレジスタの対応です（番号は Armv8-M のマニュアルで決まっています）。
CORE_REGISTERS: dict[int, int] = {
    **{index: arm.UC_ARM_REG_R0 + index for index in range(13)},
    13: arm.UC_ARM_REG_SP, 14: arm.UC_ARM_REG_LR, 15: arm.UC_ARM_REG_PC, 16: arm.UC_ARM_REG_XPSR,
    17: arm.UC_ARM_REG_MSP, 18: arm.UC_ARM_REG_PSP,
}


class BusFault(Exception):
    """存在しない番地を読み書きしたときに投げます。"""


def _component(address: int, part: int, devarch: int | None) -> dict[int, int]:
    """CoreSight の部品の ID レジスタを作ります。pyOCD は、これを読んで部品の種類を見分けます。

    ``devarch`` が ``None`` なら ROM テーブル（ほかの部品の場所を並べた表）の ID にします。
    """
    component_class: int = 0x10 if devarch is None else 0x90
    registers: dict[int, int] = {
        0xFD0: 0x04, 0xFE0: part & 0xFF, 0xFE4: 0xB0 | part >> 8, 0xFE8: 0x0B,
        0xFF0: 0x0D, 0xFF4: component_class, 0xFF8: 0x05, 0xFFC: 0xB1,
    }
    if devarch is not None:
        registers[0xFBC] = devarch
    return {address + offset: value for offset, value in registers.items()}


#: チップの中のデバッグの部品の一覧です。0xE00FE000 の表から、0xE00FF000 の表を経て、SCS・DWT・FPB にたどり着きます。
ROM_TABLES: dict[int, int] = {
    0xE00FE000: 0x00001003,
    0xE00FF000: 0xFFF0F003, 0xE00FF004: 0xFFF02003, 0xE00FF008: 0xFFF03003,
    **_component(0xE00FE000, 0x4C9, None),
    **_component(0xE00FF000, 0x4C9, None),
    **_component(0xE000E000, 0xD21, 0x47702A04),
    **_component(0xE0001000, 0xD21, 0x47701A02),
    **_component(0xE0002000, 0xD21, 0x47701A03),
}


class SimChip:
    """シミュレートしたチップです。

    デバッガ（:class:`tests.sim.probe.SimProbe`）は、``debug_read`` と ``debug_write`` だけでチップに触ります。
    テストは、中の様子（``halted``、``flash_erases`` など）を直に見て確かめてもかまいません。
    """

    def __init__(self) -> None:
        self._uc = unicorn.Uc(unicorn.UC_ARCH_ARM, unicorn.UC_MODE_THUMB | unicorn.UC_MODE_MCLASS)
        self._uc.ctl_set_cpu_model(arm.UC_CPU_ARM_CORTEX_M33)
        self._uc.mem_map(FLASH_START, FLASH_SIZE, unicorn.UC_PROT_READ | unicorn.UC_PROT_EXEC)
        self._uc.mem_map(RAM_START, RAM_SIZE)
        self._uc.mmio_map(PERIPHERAL_START, PERIPHERAL_SIZE, self._io_read, PERIPHERAL_START,
                          self._io_write, PERIPHERAL_START)
        self._uc.mmio_map(PPB_START, PPB_SIZE, self._io_read, PPB_START, self._io_write, PPB_START)
        self._uc.hook_add(unicorn.UC_HOOK_INTR, self._on_interrupt)
        self._uc.hook_add(unicorn.UC_HOOK_MEM_INVALID, self._on_invalid_access)
        self._uc.hook_add(unicorn.UC_HOOK_MEM_READ | unicorn.UC_HOOK_MEM_WRITE, self._on_access)
        self._uc.mem_write(FLASH_START, b"\xff" * FLASH_SIZE)

        #: ふつうの読み書きができるレジスタの中身です。
        self.registers: dict[int, int] = {}
        #: フラッシュを消したセクタの番地です（余計なところを消していないかを、テストで確かめます）。
        self.flash_erases: list[int] = []
        #: 動かした命令の数です。
        self.executed: int = 0
        #: デバッガがつながっているあいだ、読み書きを受け付けるかです（False にすると、線が抜けたことにします）。
        self.powered: bool = True

        self.halted: bool = False
        self._debug_enabled: bool = False
        self._step_requested: bool = False
        self._mask_interrupts: bool = False
        self._sleeping: bool = False
        self._locked_up: bool = False
        self._sticky: int = 0
        self._interrupt: int | None = None
        self._fault: tuple[int, int] | None = None
        self._watch_hit: bool = False
        self.reset()

    # ------------------------------------------------------------------
    # テストの準備に使うもの
    # ------------------------------------------------------------------

    def load(self, segments: list[tuple[int, bytes]]) -> None:
        """フラッシュに書き込み済みの状態にして、リセットします。"""
        for address, data in segments:
            self.poke(address, data)
        self.reset()

    def peek(self, address: int, size: int) -> bytes:
        """チップの時間を進めずに、メモリをのぞきます。"""
        return bytes(self._uc.mem_read(address, size))

    def poke(self, address: int, data: bytes) -> None:
        """チップの時間を進めずに、メモリを書き換えます。"""
        self._uc.mem_write(address, data)
        # Unicorn は、一度動かした命令を翻訳して覚えています。書き換えた場所のぶんは、忘れさせます。
        self._uc.ctl_remove_cache(address, address + len(data))

    # ------------------------------------------------------------------
    # デバッガからの読み書き
    # ------------------------------------------------------------------

    def debug_read(self, address: int, size: int) -> int:
        self._require_mapped(address)
        self.run(INSTRUCTIONS_PER_ACCESS)
        if self._is_io(address):
            return self._register_read(address & ~3) >> 8 * (address & 3) & ((1 << 8 * size) - 1)
        return int.from_bytes(self._uc.mem_read(address, size), "little")

    def debug_write(self, address: int, size: int, value: int) -> None:
        self._require_mapped(address)
        self.run(INSTRUCTIONS_PER_ACCESS)
        if self._is_io(address):
            self._register_write(address, value)
        elif address >= RAM_START:
            self.poke(address, value.to_bytes(size, "little"))
        # フラッシュへの直の書き込みは、本物と同じく何も起こしません（書くには制御回路を使います）。

    def _require_mapped(self, address: int) -> None:
        if not self.powered:
            raise BusFault
        in_flash: bool = FLASH_START <= address < FLASH_START + FLASH_SIZE
        in_ram: bool = RAM_START <= address < RAM_START + RAM_SIZE
        if not (in_flash or in_ram or self._is_io(address)):
            raise BusFault

    @staticmethod
    def _is_io(address: int) -> bool:
        in_peripheral: bool = PERIPHERAL_START <= address < PERIPHERAL_START + PERIPHERAL_SIZE
        return in_peripheral or PPB_START <= address < PPB_START + PPB_SIZE

    # ------------------------------------------------------------------
    # レジスタ（周辺回路とデバッグの回路）
    # ------------------------------------------------------------------

    def _io_read(self, _uc: object, offset: int, _size: int, base: int) -> int:
        return self._register_read(base + offset)

    def _io_write(self, _uc: object, offset: int, _size: int, value: int, base: int) -> None:
        self._register_write(base + offset, value)

    def _register_read(self, address: int) -> int:
        if address in READ_ONLY:
            return READ_ONLY[address]
        if address in ROM_TABLES:
            return ROM_TABLES[address]
        if address == DHCSR:
            value: int = self._debug_enabled | self.halted << 1 | self._mask_interrupts << 3 | 1 << 16
            value |= self.halted << 17 | self._sticky
            value |= (self._sleeping and not self.halted) << 18 | (self._locked_up and not self.halted) << 19
            self._sticky = 0  # 「リセットがあった」「命令が進んだ」の印は、読むと消えます
            return value
        if address == ICSR:
            return self._uc.reg_read(arm.UC_ARM_REG_IPSR)
        if address == FP_CTRL:
            return 0x10000080 | self.registers.get(FP_CTRL, 0) & 1  # 8 個のブレークポイント
        if address == 0xE0001000:
            return 0x40000000 | self.registers.get(address, 0) & 1  # 4 個のウォッチポイント
        value = self.registers.get(address, 0)
        if address == CAN0_ESR1:
            self.registers[address] = value & ~CAN0_ESR1_CLEARED_BY_READ
        elif address in WATCH_FUNCTIONS:
            self.registers[address] = value & ~WATCH_MATCHED  # 「当たった」の印は、読むと消えます
        return value

    def _register_write(self, address: int, value: int) -> None:
        if address in READ_ONLY or address in ROM_TABLES:
            return
        if address == DHCSR:
            if value >> 16 == 0xA05F:
                self._write_dhcsr(value)
        elif address == DCRSR:
            self._transfer_core_register(value)
        elif address == AIRCR:
            if value >> 16 == 0x05FA and value & 4:
                self.reset()
        elif address in (CFSR, HFSR, DFSR):
            self.registers[address] = self.registers.get(address, 0) & ~value  # 1 を書いた印が消えます
        elif address == FLASH_CONTROLLER:
            self._flash_command(value)
        else:
            self.registers[address] = value

    def _write_dhcsr(self, value: int) -> None:
        self._debug_enabled = bool(value & 1)
        self._mask_interrupts = bool(value & 8)
        if self._debug_enabled and value & 2:
            if not self.halted:
                self._halt(DFSR_HALTED)
        elif self.halted:
            self.halted = False
            self._step_requested = self._debug_enabled and bool(value & 4)
            if self._step_requested:
                self.run(1)

    def _transfer_core_register(self, value: int) -> None:
        if not self.halted:
            return
        selector: int = value & 0x7F
        if value & 1 << 16:
            data: int = self.registers.get(DCRDR, 0)
            if selector in CORE_REGISTERS:
                self._uc.reg_write(CORE_REGISTERS[selector], data | 1 if selector == 15 else data)
            elif selector == 20:
                self._uc.reg_write(arm.UC_ARM_REG_PRIMASK, data & 1)
        elif selector in CORE_REGISTERS:
            self.registers[DCRDR] = self._uc.reg_read(CORE_REGISTERS[selector])
        elif selector == 20:  # CONTROL・FAULTMASK・BASEPRI・PRIMASK を 1 つにまとめたもの
            self.registers[DCRDR] = (
                self._uc.reg_read(arm.UC_ARM_REG_CONTROL) << 24 | self._uc.reg_read(arm.UC_ARM_REG_PRIMASK)
            )
        elif selector == 26:  # MSP_S：いまは Secure の状態なので、MSP と同じです
            self.registers[DCRDR] = self._uc.reg_read(arm.UC_ARM_REG_MSP)
        else:
            self.registers[DCRDR] = 0

    def _flash_command(self, command: int) -> None:
        address: int = self.registers.get(FLASH_CONTROLLER + 4, 0)
        if command == 1:
            sector: int = address & ~(SECTOR_SIZE - 1)
            self.flash_erases.append(sector)
            self.poke(sector, b"\xff" * SECTOR_SIZE)
        elif command == 2:
            # 本物のフラッシュと同じく、書き込みは 1 を 0 にするだけです（消し忘れると、書いた値になりません）。
            old, = struct.unpack("<I", self._uc.mem_read(address, 4))
            self.poke(address, struct.pack("<I", old & self.registers.get(FLASH_CONTROLLER + 8, 0)))

    # ------------------------------------------------------------------
    # コアを動かす
    # ------------------------------------------------------------------

    @property
    def pc(self) -> int:
        return self._uc.reg_read(arm.UC_ARM_REG_PC)

    def reset(self) -> None:
        """リセットします。デバッグの設定（ブレークポイントなど）は、本物と同じく残ります。"""
        kept: set[int] = {DEMCR, DFSR, FP_CTRL}
        kept |= set(range(FP_COMP0, FP_COMP0 + 0x20)) | set(range(0xE0001000, 0xE0002000))
        self.registers = {address: value for address, value in self.registers.items() if address in kept}
        self.registers[0x400B_4014] = 1 << 23  # LPUART4 STAT：送る場所が空いています
        for register in [*CORE_REGISTERS.values(), arm.UC_ARM_REG_CONTROL, arm.UC_ARM_REG_PRIMASK]:
            self._uc.reg_write(register, 0)
        stack, start = struct.unpack("<II", self._uc.mem_read(FLASH_START, 8))
        self._uc.reg_write(arm.UC_ARM_REG_XPSR, 0x0100_0000)
        self._uc.reg_write(arm.UC_ARM_REG_MSP, stack & ~3)
        self._uc.reg_write(arm.UC_ARM_REG_LR, 0xFFFF_FFFF)
        self._uc.reg_write(arm.UC_ARM_REG_PC, start | 1)
        self._sleeping = self._locked_up = False
        self._sticky = 1 << 25
        self.halted = False
        if self._debug_enabled and self.registers.get(DEMCR, 0) & 1:
            self._halt(DFSR_VCATCH)

    def run(self, count: int) -> None:
        """命令を ``count`` 個まで進めます。止まっているときや、途中で止まったときは、そこで終わります。"""
        for _ in range(count):
            if self.halted:
                return
            pc: int = self.pc
            if self._debug_enabled and self._breakpoint_at(pc):
                # 止まっている場所と同じ番地にブレークポイントがあると、動かしてもすぐにまた止まります
                # （本物と同じです）。
                self._halt(DFSR_BKPT)
                return
            if not self._sleeping and not self._locked_up:
                self._execute(pc)
            self._advance_tick()
            if self._step_requested:
                self._halt(DFSR_HALTED)  # ウォッチポイントに当たっていれば、両方の印が立ちます
        self._sticky |= 1 << 24

    def _execute(self, pc: int) -> None:
        self._interrupt = self._fault = None
        self._watch_hit = False
        self.executed += 1
        sleeps: bool = self._uc.mem_read(pc, 2) == b"\x30\xbf" if self._is_code(pc) else False
        try:
            self._uc.emu_start(pc | 1, 0xFFFF_FFFE, count=1)
        except unicorn.UcError:
            address, kind = self._fault or (pc, unicorn.UC_MEM_FETCH_UNMAPPED)
            self._enter_hard_fault(address, precise=kind != unicorn.UC_MEM_FETCH_UNMAPPED, pc=pc)
            return
        if self._interrupt == 7:  # BKPT 命令。PC は BKPT を指したままにします
            self._uc.reg_write(arm.UC_ARM_REG_PC, pc | 1)
            self._halt(DFSR_BKPT)
        elif self._interrupt == 8:  # 割り込みからの復帰
            self._return_from_exception()
        elif sleeps:
            self._sleeping = True
        if self._watch_hit and self._debug_enabled and not self.halted:
            self._halt(DFSR_DWTTRAP)

    @staticmethod
    def _is_code(address: int) -> bool:
        return address < FLASH_START + FLASH_SIZE or RAM_START <= address < RAM_START + RAM_SIZE

    def _halt(self, reason: int) -> None:
        self.halted = True
        self._step_requested = False
        self.registers[DFSR] = self.registers.get(DFSR, 0) | reason

    def _breakpoint_at(self, address: int) -> bool:
        if not self.registers.get(FP_CTRL, 0) & 1:
            return False
        wanted: int = address | 1
        return any(self.registers.get(FP_COMP0 + 4 * index, 0) == wanted for index in range(8))

    # ------------------------------------------------------------------
    # 割り込みとフォールト
    # ------------------------------------------------------------------

    def _advance_tick(self) -> None:
        if self.registers.get(SYST_CSR, 0) & 3 != 3:
            return
        current: int = self.registers.get(SYST_CVR, 0)
        self.registers[SYST_CVR] = current - 1 if current else self.registers.get(SYST_RVR, 0)
        idle: bool = self._uc.reg_read(arm.UC_ARM_REG_IPSR) == 0
        masked: bool = self._mask_interrupts or bool(self._uc.reg_read(arm.UC_ARM_REG_PRIMASK))
        if current == 1 and idle and not masked and not self.halted:
            self._sleeping = False
            self._enter_exception(15)

    def _enter_hard_fault(self, address: int, *, precise: bool, pc: int) -> None:
        if self._uc.reg_read(arm.UC_ARM_REG_IPSR) == 3:
            # HardFault の処理の中で、またフォールトが起きると、コアは先に進めなくなります（ロックアップ）。
            self._locked_up = True
            self._uc.reg_write(arm.UC_ARM_REG_PC, LOCKUP_PC | 1)
            return
        self._uc.reg_write(arm.UC_ARM_REG_PC, pc | 1)
        self.registers[HFSR] = self.registers.get(HFSR, 0) | 1 << 30
        if precise:
            self.registers[CFSR] = self.registers.get(CFSR, 0) | 0x8200  # PRECISERR と BFARVALID
            self.registers[BFAR] = address
        else:
            self.registers[CFSR] = self.registers.get(CFSR, 0) | 0x0100  # IBUSERR
        self._enter_exception(3)

    def _enter_exception(self, number: int) -> None:
        """レジスタをスタックに積んで、ベクタテーブルの関数に移ります。"""
        registers = [arm.UC_ARM_REG_R0, arm.UC_ARM_REG_R1, arm.UC_ARM_REG_R2, arm.UC_ARM_REG_R3,
                     arm.UC_ARM_REG_R12, arm.UC_ARM_REG_LR, arm.UC_ARM_REG_PC, arm.UC_ARM_REG_XPSR]
        frame: list[int] = [self._uc.reg_read(register) for register in registers]
        stack: int = self._uc.reg_read(arm.UC_ARM_REG_MSP)
        if stack & 4:  # スタックを 8 の倍数にそろえた印を、積む xPSR に残します
            stack -= 4
            frame[7] |= 1 << 9
        stack -= 32
        self._uc.mem_write(stack, struct.pack("<8I", *frame))
        self._uc.reg_write(arm.UC_ARM_REG_XPSR, 0x0100_0000 | number)
        self._uc.reg_write(arm.UC_ARM_REG_MSP, stack)
        self._uc.reg_write(arm.UC_ARM_REG_LR, 0xFFFF_FFF9)
        handler, = struct.unpack("<I", self._uc.mem_read(self.registers.get(VTOR, 0) + 4 * number, 4))
        self._uc.reg_write(arm.UC_ARM_REG_PC, handler | 1)

    def _return_from_exception(self) -> None:
        stack: int = self._uc.reg_read(arm.UC_ARM_REG_MSP)
        r0, r1, r2, r3, r12, lr, pc, xpsr = struct.unpack("<8I", self._uc.mem_read(stack, 32))
        self._uc.reg_write(arm.UC_ARM_REG_XPSR, xpsr & ~(1 << 9))
        self._uc.reg_write(arm.UC_ARM_REG_MSP, stack + 32 + (4 if xpsr & 1 << 9 else 0))
        for register, value in ((arm.UC_ARM_REG_R0, r0), (arm.UC_ARM_REG_R1, r1), (arm.UC_ARM_REG_R2, r2),
                                (arm.UC_ARM_REG_R3, r3), (arm.UC_ARM_REG_R12, r12), (arm.UC_ARM_REG_LR, lr),
                                (arm.UC_ARM_REG_PC, pc | 1)):
            self._uc.reg_write(register, value)

    # ------------------------------------------------------------------
    # Unicorn からの知らせ
    # ------------------------------------------------------------------

    def _on_interrupt(self, uc: unicorn.Uc, number: int, _data: object) -> None:
        self._interrupt = number
        uc.emu_stop()

    def _on_invalid_access(self, _uc: object, kind: int, address: int, *_rest: object) -> bool:
        self._fault = (address, kind)
        return False

    def _on_access(self, _uc: object, kind: int, address: int, size: int, *_rest: object) -> None:
        """ウォッチポイントの番地への読み書きを見張ります。"""
        for index in range(4):
            function: int = self.registers.get(WATCH_FUNCTIONS[index], 0)
            match: int = function & 0xF
            if function & 0x10 == 0 or match not in (4, 5, 6):
                continue
            wanted: int = {4: 0, 5: unicorn.UC_MEM_WRITE, 6: unicorn.UC_MEM_READ}[match]
            start: int = self.registers.get(DWT_COMP0 + 16 * index, 0)
            length: int = 1 << (function >> 10 & 3)
            if (wanted in (0, kind)) and start < address + size and address < start + length:
                self._watch_hit = True
                self.registers[WATCH_FUNCTIONS[index]] = function | WATCH_MATCHED
