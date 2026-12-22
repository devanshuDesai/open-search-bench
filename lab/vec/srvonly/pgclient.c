/* A compiled client for Postgres: N threads, each with its own connection, run the same query set at once.
 * Each query is a prepared statement with the vector sent in pgvector's binary form and the result read in
 * binary, so the client spends as little CPU a query as libpq allows.
 *
 *   pgclient CONNINFO QUERIES_F32 DIM NQ CLIENTS SQL OUT_IDS [SET ...]
 *
 * QUERIES_F32: NQ * DIM little-endian float32. SQL has one parameter, $1, the query vector, and returns the
 * ids (int4) of the rows found. Every SET statement runs in each connection first. Each thread runs 10
 * queries untimed, then all start together and each runs the NQ queries once. Prints one line:
 *   queries=... wall_s=... qps=... cli_cpu_ms=... ms_median=... ms_p95=...
 * (latencies over every query of every thread). OUT_IDS gets the ids of thread 0, one query a line.
 * With SRV_PID set (the postmaster's pid), also srv_cpu_ms: the server's CPU a query over the timed part,
 * from /proc: the postmaster's own and reaped children's time, and its live children's.
 * Build: cc -O2 -o pgclient pgclient.c -I$(pg_config --includedir) -L$(pg_config --libdir) -lpq -lpthread -lm */
#include <libpq-fe.h>
#include <dirent.h>
#include <unistd.h>
#include <arpa/inet.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <time.h>

static const char *conninfo, *sql, *out_ids;
static int dim, nq, nclients, nsets;
static char **sets;
static float *queries;
static double *lat; /* nclients * nq */
static double *t0s, *t1s;
static pthread_barrier_t ready, done;

/* fields 14 to 17 of /proc/PID/stat (utime, stime, cutime, cstime) in seconds, and field 4 (ppid) */
static int stat_of(const char *pid, double t[4], long *ppid) {
    char path[64], buf[1024]; snprintf(path, sizeof path, "/proc/%s/stat", pid);
    FILE *f = fopen(path, "r"); if (!f) return 0;
    size_t n = fread(buf, 1, sizeof buf - 1, f); fclose(f); buf[n] = 0;
    char *p = strrchr(buf, ')'); if (!p) return 0;
    long v[20] = {0}; int k = 0; char *save, *tok = strtok_r(p + 2, " ", &save);
    while (tok && k < 20) { v[k++] = strtol(tok, NULL, 10); tok = strtok_r(NULL, " ", &save); }
    double hz = (double)sysconf(_SC_CLK_TCK);
    *ppid = v[1]; for (int i = 0; i < 4; i++) t[i] = v[11 + i] / hz; /* v[0] is field 3 */
    return 1;
}
static double srv_cpu(long pm) {
    char me[32]; snprintf(me, sizeof me, "%ld", pm); double t[4]; long pp;
    if (!stat_of(me, t, &pp)) return -1;
    double s = t[0] + t[1] + t[2] + t[3];
    DIR *d = opendir("/proc"); struct dirent *e;
    while ((e = readdir(d))) if (e->d_name[0] >= '1' && e->d_name[0] <= '9' && stat_of(e->d_name, t, &pp) && pp == pm) s += t[0] + t[1];
    closedir(d); return s;
}

static double now(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec + t.tv_nsec * 1e-9; }
static int cmp(const void *a, const void *b) { double x = *(const double *)a, y = *(const double *)b; return (x > y) - (x < y); }

static void die(PGconn *c, const char *what) { fprintf(stderr, "%s: %s\n", what, c ? PQerrorMessage(c) : ""); exit(1); }

static void *run(void *arg) {
    int me = (int)(intptr_t)arg;
    PGconn *c = PQconnectdb(conninfo);
    if (PQstatus(c) != CONNECTION_OK) die(c, "connect");
    for (int i = 0; i < nsets; i++) {
        PGresult *r = PQexec(c, sets[i]);
        if (PQresultStatus(r) != PGRES_COMMAND_OK) die(c, sets[i]);
        PQclear(r);
    }
    PGresult *r = PQexec(c, "SELECT 'vector'::regtype::oid");
    if (PQresultStatus(r) != PGRES_TUPLES_OK) die(c, "vector oid");
    Oid vt = (Oid)strtoul(PQgetvalue(r, 0, 0), NULL, 10);
    PQclear(r);
    r = PQprepare(c, "q", sql, 1, &vt);
    if (PQresultStatus(r) != PGRES_COMMAND_OK) die(c, "prepare");
    PQclear(r);
    /* every query in pgvector's binary form, before the clock: int16 dim, int16 0, dim float4, big-endian */
    int len = 4 + 4 * dim;
    char *bufs = malloc((size_t)nq * len);
    for (int q = 0; q < nq; q++) {
        char *b = bufs + (size_t)q * len;
        uint16_t d = htons((uint16_t)dim), z = 0;
        memcpy(b, &d, 2); memcpy(b + 2, &z, 2);
        for (int j = 0; j < dim; j++) { uint32_t u; memcpy(&u, &queries[(size_t)q * dim + j], 4); u = htonl(u); memcpy(b + 4 + 4 * j, &u, 4); }
    }
    int fmt = 1;
    FILE *ids = (me == 0 && out_ids) ? fopen(out_ids, "w") : NULL;
    for (int pass = 0; pass < 2; pass++) {
        if (pass == 1) { pthread_barrier_wait(&ready); t0s[me] = now(); }
        int n = pass == 0 ? (nq < 10 ? nq : 10) : nq;
        for (int q = 0; q < n; q++) {
            const char *v = bufs + (size_t)q * len;
            double s = now();
            r = PQexecPrepared(c, "q", 1, &v, &len, &fmt, 1);
            if (PQresultStatus(r) != PGRES_TUPLES_OK) die(c, "query");
            if (pass == 1) {
                lat[(size_t)me * nq + q] = now() - s;
                if (ids) {
                    for (int i = 0; i < PQntuples(r); i++) { uint32_t u; memcpy(&u, PQgetvalue(r, i, 0), 4); fprintf(ids, i ? " %d" : "%d", (int32_t)ntohl(u)); }
                    fputc('\n', ids);
                }
            }
            PQclear(r);
        }
    }
    t1s[me] = now();
    pthread_barrier_wait(&done);
    if (ids) fclose(ids);
    free(bufs);
    PQfinish(c);
    return NULL;
}

int main(int argc, char **argv) {
    if (argc < 8) { fprintf(stderr, "usage: pgclient CONNINFO QUERIES_F32 DIM NQ CLIENTS SQL OUT_IDS [SET ...]\n"); return 2; }
    conninfo = argv[1]; dim = atoi(argv[3]); nq = atoi(argv[4]); nclients = atoi(argv[5]); sql = argv[6];
    out_ids = strcmp(argv[7], "-") ? argv[7] : NULL; sets = argv + 8; nsets = argc - 8;
    queries = malloc((size_t)nq * dim * 4);
    FILE *f = fopen(argv[2], "rb");
    if (!f || fread(queries, 4, (size_t)nq * dim, f) != (size_t)nq * dim) { fprintf(stderr, "short queries file\n"); return 1; }
    fclose(f);
    lat = calloc((size_t)nclients * nq, sizeof(double)); t0s = calloc(nclients, sizeof(double)); t1s = calloc(nclients, sizeof(double));
    pthread_barrier_init(&ready, NULL, nclients + 1);
    pthread_barrier_init(&done, NULL, nclients + 1);
    long pm = getenv("SRV_PID") ? atol(getenv("SRV_PID")) : 0;
    pthread_t *th = malloc(nclients * sizeof(pthread_t));
    for (int i = 0; i < nclients; i++) pthread_create(&th[i], NULL, run, (void *)(intptr_t)i);
    pthread_barrier_wait(&ready); /* every thread warmed */
    struct rusage u0, u1;
    getrusage(RUSAGE_SELF, &u0);
    double s0 = pm ? srv_cpu(pm) : 0;
    pthread_barrier_wait(&done); /* every thread timed */
    double s1 = pm ? srv_cpu(pm) : 0;
    getrusage(RUSAGE_SELF, &u1);
    for (int i = 0; i < nclients; i++) pthread_join(th[i], NULL);
    double t0 = t0s[0], t1 = t1s[0];
    for (int i = 1; i < nclients; i++) { if (t0s[i] < t0) t0 = t0s[i]; if (t1s[i] > t1) t1 = t1s[i]; }
    double cpu = (u1.ru_utime.tv_sec - u0.ru_utime.tv_sec) + (u1.ru_utime.tv_usec - u0.ru_utime.tv_usec) * 1e-6
               + (u1.ru_stime.tv_sec - u0.ru_stime.tv_sec) + (u1.ru_stime.tv_usec - u0.ru_stime.tv_usec) * 1e-6;
    size_t all = (size_t)nclients * nq;
    qsort(lat, all, sizeof(double), cmp);
    printf("queries=%zu wall_s=%.3f qps=%.0f cli_cpu_ms=%.4f srv_cpu_ms=%.4f ms_median=%.3f ms_p95=%.3f\n", all, t1 - t0, all / (t1 - t0),
           cpu * 1e3 / all, pm ? (s1 - s0) * 1e3 / all : -1.0, lat[all / 2] * 1e3, lat[(size_t)(all * 0.95)] * 1e3);
    return 0;
}
