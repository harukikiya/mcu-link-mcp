/* flash algorithm（flash_algo.c）の置き方です。pyOCD は、PrgCode が番地 0 から始まる形を求めます。 */
ENTRY(Init)

SECTIONS
{
  PrgCode 0x0 : { KEEP(*(PrgCode)) }
  PrgData : { *(.data .data.* .bss .bss.*) }
  DevDscr : { KEEP(*(DevDscr)) }
  /DISCARD/ : { *(.ARM.exidx* .ARM.extab* .comment) }
}
