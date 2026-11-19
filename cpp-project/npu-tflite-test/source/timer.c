/*
 * Copyright 2018-2020 NXP
 * All rights reserved.
 *
 * SPDX-License-Identifier: BSD-3-Clause
 */

#include "board.h"
#include "timer.h"

#include <stdint.h>
#if defined(__ICCARM__) || defined(__ARMCC_VERSION) || defined(__REDLIB__)
#include <time.h>
#else
#include <sys/time.h>
#endif

/*******************************************************************************
 * Definitions
 ******************************************************************************/

/*! @brief Timer settings */
#define SYSTICK_PRESCALE 1U
#define TICK_PRIORITY 1U

/*******************************************************************************
 * Variables
 ******************************************************************************/

volatile uint32_t msTicks;

/*******************************************************************************
 * Code
 ******************************************************************************/

void SysTick_Handler(void)
{
    msTicks++;
}

void TIMER_Init(void)
{
    uint32_t priorityGroup = NVIC_GetPriorityGrouping();

#if (defined(CPU_MIMXRT2663AHP8A) || defined(CPU_MIMXRT2663CHPAA) || defined(CPU_MIMXRT2663CVVAA) || defined(CPU_MIMXRT2663DHPAA) || defined(CPU_MIMXRT2663DVVAA) || defined(CPU_MIMXRT2663XHP8A) || defined(CPU_MIMXRT2663XVV8A))
    SysTick_Config(CLOCK_GetRootClockFreq(kCLOCK_Root_CMPT_cpu_clk) / (SYSTICK_PRESCALE * 1000U));
#else
    SysTick_Config(CLOCK_GetFreq(kCLOCK_CoreSysClk) / (SYSTICK_PRESCALE * 1000U));
#endif
    NVIC_SetPriority(SysTick_IRQn, NVIC_EncodePriority(priorityGroup, TICK_PRIORITY, 0U));
}

int TIMER_GetTimeInUS(void)
{
    /* msTicks e SysTick->VAL são lidos separadamente, então o SysTick pode dar
     * a volta entre as duas leituras e o tempo pular 1 ms para frente ou para
     * trás (já aconteceu: uma inferência de 321 us foi medida como -678 us).
     * - Se a interrupção rodar no meio, msTicks muda: lê tudo de novo.
     * - Se o SysTick já deu a volta mas a interrupção ainda está pendente,
     *   msTicks está atrasado: conta esse 1 ms aqui. VAL alto (contador recém
     *   recarregado) indica que a volta foi antes da leitura de VAL. */
    uint32_t ms;
    uint32_t val;
    uint32_t pending;
    do
    {
        ms      = msTicks;
        val     = SysTick->VAL;
        pending = SCB->ICSR & SCB_ICSR_PENDSTSET_Msk;
    } while (ms != msTicks);
    if (pending && val > (SysTick->LOAD / 2U))
    {
        ms++;
    }

#if (defined(CPU_MIMXRT2663AHP8A) || defined(CPU_MIMXRT2663CHPAA) || defined(CPU_MIMXRT2663CVVAA) || defined(CPU_MIMXRT2663DHPAA) || defined(CPU_MIMXRT2663DVVAA) || defined(CPU_MIMXRT2663XHP8A) || defined(CPU_MIMXRT2663XVV8A))
    int us = (CLOCK_GetRootClockFreq(kCLOCK_Root_CMPT_cpu_clk)/1000 - val) / (CLOCK_GetRootClockFreq(kCLOCK_Root_CMPT_cpu_clk) / 1000000);
#else
    int us = ((SystemCoreClock / 1000) - val) / (SystemCoreClock / 1000000);
#endif
    us += ms * 1000;
    return us;
}

#if defined(__ARMCC_VERSION) || defined(__REDLIB__)

clock_t clock ()
{
    return ((uint64_t)TIMER_GetTimeInUS() * CLOCKS_PER_SEC) / 1000000;
}

#elif defined(__ICCARM__)

int timespec_get(struct timespec* ts, int base)
{
    int us = TIMER_GetTimeInUS();
    ts->tv_sec = us / 1000000;
    ts->tv_nsec = (us % 1000000) * 1000;
    return TIME_UTC ;
}

#else

int gettimeofday(struct timeval *__restrict __p,void *__restrict __tz){
    int us = TIMER_GetTimeInUS();
    __p->tv_sec = us / 1000000;
    __p->tv_usec = us % 1000000;
    return 0;
}

#endif
