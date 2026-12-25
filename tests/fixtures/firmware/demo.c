/**
 * @file
 * @brief テスト用の小さなファームウェアです。シミュレートしたチップ（tests/sim/）の上で動かします。
 *
 * 本物のファームウェアによくある形（SysTick の割り込み、周期の処理、static の構造体、列挙型、ビットフィールド、
 * ポインタ、リングバッファ）を、ひととおり入れてあります。変数の読み取り、ブレークポイント、バックトレース、
 * フォールトの調べ方を、これで確かめます。
 *
 * 直したら scripts/make_fixtures.py で ELF を作り直します。
 */
#include <stdint.h>

#include "lib/checksum.h"

#define REG32(address) (*(volatile uint32_t *)(address))

/** SysTick のレジスタです（Cortex-M の決まった番地）。 */
#define SYST_CSR REG32(0xE000E010U)
#define SYST_RVR REG32(0xE000E014U)

/** SysTick の割り込みを何命令ごとに起こすかです（シミュレートしたチップは、1 命令を 1 クロックと数えます）。 */
#define TICK_RELOAD 400U

/** 動作の状態です。値が飛んでいるのは、名前のない値を読んだときの表示を確かめるためです。 */
typedef enum
{
    DEMO_MODE_IDLE  = 0,
    DEMO_MODE_RUN   = 1,
    DEMO_MODE_ERROR = 7
} demo_mode_t;

/** 様子をまとめた構造体です。 */
typedef struct
{
    uint32_t count;          /**< 周期の処理をした回数 */
    int16_t temperature_raw; /**< 温度の生値（負の数もあります） */
    demo_mode_t mode;        /**< 動作の状態 */
    struct
    {
        uint8_t enabled : 1;
        uint8_t level : 3;
    } flags;
    float ratio;
    const char *label;
} demo_status_t;

/** 同じ場所を 2 とおりに読む共用体です。 */
typedef union
{
    uint32_t word;
    uint8_t bytes[4];
} demo_word_t;

/** 自分自身を指すポインタのある構造体です（型をたどるときに、終わらなくならないことを確かめます）。 */
typedef struct demo_node
{
    int32_t value;
    struct demo_node *next;
} demo_node_t;

/** 時刻です。SysTick の割り込みだけが書きます。 */
static volatile uint32_t s_ticks;

static demo_status_t s_status = {
    .temperature_raw = -40,
    .mode            = DEMO_MODE_IDLE,
    .flags           = {.enabled = 1U, .level = 5U},
    .ratio           = 0.5F,
    .label           = "sensor",
};

static demo_status_t *s_current = &s_status;
static uint8_t s_ring[100];

/** 周期の処理で計算した値の合計です。lib/checksum.c にも、同じ名前の変数があります。 */
static int32_t s_total;

static demo_word_t s_word = {.word = 0x11223344U};
static demo_node_t s_tail = {.value = 2, .next = 0};
static demo_node_t s_head = {.value = 1, .next = &s_tail};
static void (*s_callback)(uint32_t);
static int32_t s_matrix[2][3] = {{1, 2, 3}, {4, 5, 6}};

char g_message[16] = "hello";

/** 1 にすると、次の周期の処理で、わざと存在しない番地を読みます（HardFault の調べ方を確かめるため）。 */
volatile uint32_t g_fault_request;

/** 1 にすると、次の周期の処理で、割り込みを待って眠ります（WFI）。 */
volatile uint32_t g_sleep_request;

void SysTick_Handler(void)
{
    s_ticks++;
}

/** demo_unused だけが使う変数です。一緒に捨てられて、型の情報だけが、番地 0 のまま ELF に残ります。 */
static uint32_t s_unused;

/** どこからも呼ばないので、リンカが捨てます。捨てた関数の行番号の情報は、番地 0 のまま ELF に残ります。 */
void demo_unused(uint32_t value)
{
    s_unused = value; /* DEMO_UNUSED_LINE */
}

__attribute__((noinline)) static int32_t demo_scale(int32_t raw, int32_t gain)
{
    int32_t scaled = raw * gain;
    return scaled / 4; /* DEMO_SCALE_RETURN */
}

/** demo_step と main の両方に埋め込まれます。1 行のコードが、2 か所の番地にあることになります。 */
__attribute__((always_inline)) static inline int32_t demo_double(uint32_t value)
{
    return (int32_t)(value + value); /* DEMO_INLINE */
}

__attribute__((noinline)) static uint32_t demo_read_word(const uint32_t *address)
{
    return *address; /* DEMO_BAD_READ */
}

__attribute__((noinline)) static void demo_step(uint32_t now)
{
    static uint32_t calls;
    int32_t scaled = demo_scale(s_status.temperature_raw, 10); /* DEMO_CALL_SCALE */

    calls++;
    s_total += scaled;
    s_ring[calls % sizeof s_ring] = (uint8_t)(scaled + (int32_t)now);
    (void)checksum_add(s_ring[calls % sizeof s_ring]);
    s_matrix[0][1] = demo_double(now);
    s_status.count++; /* DEMO_COUNT_UP */

    if (g_fault_request != 0U)
    {
        s_status.count = demo_read_word((const uint32_t *)0xCCCCCCC0U); /* DEMO_CALL_BAD_READ */
    }
    if (g_sleep_request != 0U)
    {
        __asm volatile("wfi");
    }
}

int main(void)
{
    SYST_RVR = TICK_RELOAD;
    SYST_CSR = 7U;

    s_callback    = demo_step;
    s_status.mode = DEMO_MODE_RUN;

    uint32_t last = s_ticks;
    for (;;)
    {
        uint32_t now = s_ticks; /* DEMO_LOOP */
        if (now != last)
        {
            last = now;
            s_callback(now);
            s_matrix[0][2] = demo_double(now);
        }
        if (s_current->mode == DEMO_MODE_ERROR || s_word.word == 0U || s_head.next == 0 || s_matrix[0][0] == 0 ||
            g_message[0] == '\0')
        {
            __asm volatile("bkpt #0");
        }
    }
}

/* ------------------------------------------------------------------------------------------------
 * スタートアップ
 * ------------------------------------------------------------------------------------------------ */

extern uint32_t __stack_top[];
extern uint32_t __data_load[];
extern uint32_t __data_start[];
extern uint32_t __data_end[];
extern uint32_t __bss_start[];
extern uint32_t __bss_end[];

void Reset_Handler(void);
void HardFault_Handler(void);

/** 電源を入れたときに最初に動く関数です。変数の初期値を RAM に写してから、main を呼びます。 */
void Reset_Handler(void)
{
    const uint32_t *from = __data_load;
    for (uint32_t *to = __data_start; to < __data_end; to++)
    {
        *to = *from++;
    }
    for (uint32_t *to = __bss_start; to < __bss_end; to++)
    {
        *to = 0U;
    }
    (void)main();
}

/** フォールトが起きたら、その場で回り続けます（NXP の SDK の既定の関数と同じく、LR を壊しません）。 */
__attribute__((naked)) void HardFault_Handler(void)
{
    __asm volatile("b .");
}

typedef void (*vector_t)(void);

/** ベクタテーブルです。先頭がスタックの初めの値、次がリセットの番地です。 */
__attribute__((section(".interrupts"), used)) static const vector_t s_vectors[16] = {
    (vector_t)__stack_top, Reset_Handler, HardFault_Handler, HardFault_Handler,
    HardFault_Handler,     HardFault_Handler, HardFault_Handler, HardFault_Handler,
    0, 0, 0, HardFault_Handler, HardFault_Handler, 0, HardFault_Handler, SysTick_Handler,
};
