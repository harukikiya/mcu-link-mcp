/* テスト用のファームウェア（demo.c）の、メモリの置き方です。
 *
 * ベクタテーブルを 0x0、コードを 0x400 から置くのは、MCXN947 の SDK のリンカスクリプトの並べ方に合わせるためです。
 * リンカが捨てた関数の行番号の情報（番地 0 のまま残ります）が、ベクタテーブルの場所と重なることも、本物と同じになります。
 */
ENTRY(Reset_Handler)

MEMORY
{
  m_interrupts (RX) : ORIGIN = 0x00000000, LENGTH = 0x00000400
  m_text       (RX) : ORIGIN = 0x00000400, LENGTH = 0x0003FC00
  m_data       (RW) : ORIGIN = 0x20000000, LENGTH = 0x00010000
}

SECTIONS
{
  .interrupts : { KEEP(*(.interrupts)) } > m_interrupts

  .text : ALIGN(4)
  {
    *(.text .text.*)
    *(.rodata .rodata.*)
    . = ALIGN(4);
  } > m_text

  .data : ALIGN(4)
  {
    __data_start = .;
    *(.data .data.*)
    . = ALIGN(4);
    __data_end = .;
  } > m_data AT > m_text
  __data_load = LOADADDR(.data);

  .bss (NOLOAD) : ALIGN(4)
  {
    __bss_start = .;
    *(.bss .bss.* COMMON)
    . = ALIGN(4);
    __bss_end = .;
  } > m_data

  __stack_top = ORIGIN(m_data) + LENGTH(m_data);

  /DISCARD/ : { *(.ARM.exidx* .ARM.extab*) }
}
