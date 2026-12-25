/**
 * @file
 * @brief 別のファイルにある部品です。
 *
 * demo.c と同じ名前の static 変数（s_total）を持っています。同じ名前の変数が 2 つあるときに、
 * ファイルの名前を付けて選べることを確かめるためです。
 */
#include "checksum.h"

static uint32_t s_total;

uint32_t checksum_add(uint8_t value)
{
    s_total += value; /* CHECKSUM_ADD */
    return s_total;
}
