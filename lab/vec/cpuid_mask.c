/* Makes a program see an older x86 CPU: the CPUID instruction faults (arch_prctl ARCH_SET_CPUID, Linux 4.12
   and a CPU with cpuid_fault), and this handler answers it with the features of CPU_AS taken out:
     avx2   no AVX-512 and nothing newer (as Haswell)
     sse    no AVX, F16C, FMA, AVX2 or BMI either (as Nehalem)
   Only what a program asks CPUID for is hidden: an instruction used without asking still runs (qemu-user
   shows that kind). The setting passes to threads and forked processes, not through exec: LD_PRELOAD does.
     gcc -O2 -shared -fPIC -o cpuid_mask.so cpuid_mask.c;  CPU_AS=avx2 LD_PRELOAD=./cpuid_mask.so program */
#define _GNU_SOURCE
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <sys/syscall.h>
#include <ucontext.h>
#include <unistd.h>

static int sse;
static long faults(int on) { return syscall(SYS_arch_prctl, 0x1012 /* ARCH_SET_CPUID */, on ? 0 : 1); }

static void answer(int sig, siginfo_t *info, void *context) {
    greg_t *r = ((ucontext_t *)context)->uc_mcontext.gregs;
    const unsigned char *at = (const unsigned char *)r[REG_RIP];
    (void)info;
    if (at[0] != 0x0f || at[1] != 0xa2) { signal(sig, SIG_DFL); return; } /* another fault: happens again, unhandled */
    unsigned a = (unsigned)r[REG_RAX], b, c = (unsigned)r[REG_RCX], d, leaf = a, sub = c;
    faults(0);
    __asm__ volatile("cpuid" : "+a"(a), "=b"(b), "+c"(c), "=d"(d));
    faults(1);
    if (leaf == 7 && sub == 0) {
        b &= ~(1u << 16 | 1u << 17 | 1u << 21 | 1u << 26 | 1u << 27 | 1u << 28 | 1u << 30 | 1u << 31);
        c &= ~(1u << 1 | 1u << 6 | 1u << 8 | 1u << 9 | 1u << 10 | 1u << 11 | 1u << 12 | 1u << 14);
        d &= ~(1u << 2 | 1u << 3 | 1u << 8 | 1u << 22 | 1u << 23 | 1u << 24 | 1u << 25);
        if (sse) b &= ~(1u << 3 | 1u << 5 | 1u << 8);
    } else if (leaf == 7) a = b = c = d = 0;
    else if (leaf == 1 && sse) c &= ~(1u << 12 | 1u << 28 | 1u << 29);
    else if (leaf == 0x80000001u && sse) c &= ~(1u << 5);
    r[REG_RAX] = a, r[REG_RBX] = b, r[REG_RCX] = c, r[REG_RDX] = d, r[REG_RIP] += 2;
}

__attribute__((constructor)) static void begin(void) {
    const char *as = getenv("CPU_AS");
    if (!as || !*as) return;
    sse = !strcmp(as, "sse");
    struct sigaction act = {0};
    act.sa_sigaction = answer, act.sa_flags = SA_SIGINFO | SA_NODEFER;
    sigaction(SIGSEGV, &act, NULL);
    if (faults(1)) { static const char m[] = "cpuid_mask: this machine cannot make CPUID fault\n"; (void)!write(2, m, sizeof m - 1); _exit(77); }
}
