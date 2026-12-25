/**
 * @file
 * @brief シミュレートしたチップの、フラッシュを消して書くための小さなプログラムです（CMSIS-Pack の flash algorithm）。
 *
 * pyOCD は、このプログラムをチップの RAM に送り込み、チップ自身に動かしてもらってフラッシュを書きます。
 * 本物の pack に入っている .FLM ファイルと同じ形（関数の名前、FlashDevice の構造体、セクションの名前）にしてあります。
 *
 * 書き込み先は、tests/sim/chip.py にある、シミュレートしたフラッシュの制御回路です。
 */
#include <stdint.h>

#define FLASH_CMD (*(volatile uint32_t *)0x40043000U)
#define FLASH_ADDR (*(volatile uint32_t *)0x40043004U)
#define FLASH_DATA (*(volatile uint32_t *)0x40043008U)
#define FLASH_STATUS (*(volatile uint32_t *)0x4004300CU)

#define CMD_ERASE_SECTOR 1U
#define CMD_PROGRAM_WORD 2U

#define CODE __attribute__((section("PrgCode"), used))

CODE int Init(unsigned long address, unsigned long clock, unsigned long operation)
{
    (void)address;
    (void)clock;
    (void)operation;
    return 0;
}

CODE int UnInit(unsigned long operation)
{
    (void)operation;
    return 0;
}

CODE int EraseSector(unsigned long address)
{
    FLASH_ADDR = address;
    FLASH_CMD  = CMD_ERASE_SECTOR;
    return (int)FLASH_STATUS;
}

CODE int ProgramPage(unsigned long address, unsigned long size, const uint32_t *data)
{
    for (unsigned long offset = 0U; offset < size; offset += 4U)
    {
        FLASH_ADDR = address + offset;
        FLASH_DATA = *data++;
        FLASH_CMD  = CMD_PROGRAM_WORD;
        if (FLASH_STATUS != 0U)
        {
            return 1;
        }
    }
    return 0;
}

/** フラッシュの大きさや、1 回に書く大きさを pyOCD に伝える構造体です（形は CMSIS-Pack で決まっています）。 */
struct FlashDevice
{
    uint16_t version;
    char name[128];
    uint16_t type;
    uint32_t start;
    uint32_t size;
    uint32_t page_size;
    uint32_t reserved;
    uint8_t empty_value;
    uint8_t padding[3];
    uint32_t program_timeout_ms;
    uint32_t erase_timeout_ms;
    struct
    {
        uint32_t size;
        uint32_t start;
    } sectors[2];
} __attribute__((packed));

__attribute__((section("DevDscr"), used)) const struct FlashDevice FlashDevice = {
    .version            = 0x0101U,
    .name               = "SIM947 256KB Flash",
    .type               = 1U,
    .start              = 0x00000000U,
    .size               = 0x00040000U,
    .page_size          = 0x00000080U,
    .empty_value        = 0xFFU,
    .program_timeout_ms = 100U,
    .erase_timeout_ms   = 1000U,
    .sectors            = {{0x2000U, 0x0U}, {0xFFFFFFFFU, 0xFFFFFFFFU}},
};
