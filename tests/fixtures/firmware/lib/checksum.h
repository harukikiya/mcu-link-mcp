/**
 * @file
 * @brief 足し算だけの、簡単なチェックサムです。
 */
#ifndef CHECKSUM_H
#define CHECKSUM_H

#include <stdint.h>

/** 値を足して、いままでの合計を返します。 */
uint32_t checksum_add(uint8_t value);

#endif
