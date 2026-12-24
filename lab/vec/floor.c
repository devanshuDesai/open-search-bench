// The arithmetic floor of a filtered search (JOURNAL P156): int8 dot products of 768 dimensions over m rows picked at random from 1M in
// memory, keeping the best 10, on one core. Build: gcc -O3 -o /tmp/floor lab/vec/floor.c (needs AVX-512 VNNI).
#include <immintrin.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
#define D 768
static double now(){struct timespec t;clock_gettime(CLOCK_THREAD_CPUTIME_ID,&t);return t.tv_sec*1e6+t.tv_nsec/1e3;}
__attribute__((target("avx512f,avx512bw,avx512vnni"))) static int dot(const uint8_t*a,const int8_t*b){__m512i s=_mm512_setzero_si512();for(int i=0;i<D;i+=64)s=_mm512_dpbusd_epi32(s,_mm512_loadu_si512(a+i),_mm512_loadu_si512(b+i));return _mm512_reduce_add_epi32(s);}
int main(){size_t n=1000000;int8_t*x=aligned_alloc(64,n*D);if(!x)return 1;for(size_t i=0;i<n*D/8;i++)((uint64_t*)x)[i]=i*0x9E3779B97F4A7C15ull;uint8_t q[D];for(int i=0;i<D;i++)q[i]=i*37;
 for(int m=100;m<=10000;m*=10){double best=1e18,sum=0;long k=0;for(int r=0;r<200;r++){uint32_t s=r*7919+1;static uint32_t ids[10000];for(int i=0;i<m;i++){s=s*1664525u+1013904223u;ids[i]=(uint64_t)s*n>>32;}
  double t=now();int top[10];for(int i=0;i<10;i++)top[i]=-2147483647;for(int i=0;i<m;i++){if(i+8<m)for(int c=0;c<D;c+=64)_mm_prefetch((char*)(x+(size_t)ids[i+8]*D+c),_MM_HINT_T0);int v=dot(q,x+(size_t)ids[i]*D);if(v>top[9]){int j=9;while(j&&top[j-1]<v){top[j]=top[j-1];j--;}top[j]=v;}}
  k+=top[0];t=now()-t;sum+=t;if(t<best)best=t;}printf("%d rows kept: %.0f us mean, %.0f us best (%ld)\n",m,sum/200,best,k%7);}
}
