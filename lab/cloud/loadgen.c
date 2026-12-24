/* Load generator for vector searches: Postgres (libpq, binary) or Qdrant (gRPC over plain HTTP/2).
 *
 *   loadgen -d CONNINFO -q QUERIES.f32 -D DIM -s 'WEIGHT:LIMIT:SQL' [...]            Postgres
 *   loadgen --qdrant HOST:PORT --collection C --limit 10 --ef 128 -q ... -D ...      Qdrant
 *
 *   -d CONNINFO      libpq connection string, may list many hosts. Given more than once: thread i uses the
 *                    (i mod n)-th; with --scatter every thread asks all of them at once and merges by distance
 *   -s W:K:SQL       a statement, its weight and its LIMIT; may be repeated. $1 is the query vector; $2, if
 *                    used, an int4 drawn from a Zipf law (-z). Column 1 is the id (int4 or int8); with
 *                    --scatter column 2 is the distance (float8)
 *   -S 'SET ...'     run in each new connection; may be repeated
 *   --type T         type of $1: halfvec (default) or vector
 *   -z N:THETA       Zipf law over 1..N for $2
 *   -T FILE -K K     truth: K int32 ids a query, nearest first; scored for the statements without $2
 *   -n THREADS       connections (one a thread)
 *   -t SEC -w SEC    timed seconds; untimed seconds before them
 *   -r RATE          open loop: RATE queries a second with Poisson arrivals. A free thread takes the next
 *                    arrival; the latency counts from the arrival's scheduled time, so a wait for a free
 *                    connection counts too. Without -r: closed loop, each thread asks again at once
 *   --once           closed loop, every query once over all threads, then stop
 *   --keep           on an error connect again and ask the same query again until it is answered (the
 *                    latency then covers the outage); without --keep an error ends the run
 *   -o FILE          JSON lines: one a window (--window SEC), one for each gap in service, one an error (at most 200)
 *   --gap MS         a gap in service: no thread got an answer for MS milliseconds
 *   --seed N
 *
 * Each thread asks the queries in a random order of its own, again and again. Prints "#begin" and "#end" at the
 * ends of the timed part (the caller reads the server's counters then), and last one JSON object.
 * Build: cc -O2 -Wall -o loadgen loadgen.c -I$(pg_config --includedir) -L$(pg_config --libdir) -lpq -lpthread -lm */
#define _GNU_SOURCE
#include <libpq-fe.h>
#include <arpa/inet.h>
#include <endian.h>
#include <errno.h>
#include <getopt.h>
#include <math.h>
#include <netdb.h>
#include <netinet/tcp.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#define SUB 7                       /* histogram: 128 buckets an octave of nanoseconds, so within 0.8% */
#define HN ((64 - SUB + 1) << SUB)
#define MAXS 8
#define MAXD 16
#define MAXK 1000

typedef struct { uint64_t n, shorts, rn, unserved; double hits, hits2, sum, max; uint32_t h[HN]; } Acc;
typedef struct { double w; int k, zipf; const char *sql; } Stmt;
typedef struct { int fd; int64_t cwin; uint32_t sid; size_t eaten; char *buf; size_t cap; } H2;
typedef struct {
    int id; pthread_t t; pthread_mutex_t mu; uint64_t rng; int *perm, at;
    Acc total[MAXS], win; uint64_t err, werr, reconnects; PGconn *c[MAXD]; H2 h2; char *req; size_t reqcap;
} Th;

static const char *dsn[MAXD], *sets[32], *vtype = "halfvec", *qfile, *tfile, *outfile, *qhost, *coll;
static int nd, nsets, ns, dim, nq, tk, nth = 1, scatter, once, keep, ef, glimit = 10, zn;
static double secs = 10, warm = 1, rate, window = 10, gap_ms = 250, ztheta = 1, oversampling;
static uint64_t seed = 1;
static Stmt st[MAXS];
static float *qv; static int32_t *truth; static char *pv; static int plen; static double *zcdf;
static Th *th; static FILE *out;
static pthread_mutex_t omu = PTHREAD_MUTEX_INITIALIZER, smu = PTHREAD_MUTEX_INITIALIZER;
static pthread_barrier_t ready;
static double t_start, t_meas, t_end, next_due, epoch0; /* seconds, CLOCK_MONOTONIC; epoch0 + t is the epoch time */
static atomic_int once_at, live, nerrlog; static int *once_perm;
static _Atomic double last_ok; static atomic_uint_fast64_t gaps; static double max_gap;

static double now(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec + t.tv_nsec * 1e-9; }
static void die(const char *a, const char *b) { fprintf(stderr, "loadgen: %s: %s\n", a, b); exit(1); }
static uint64_t rnd(uint64_t *s) { /* splitmix64 */
    uint64_t z = (*s += 0x9E3779B97F4A7C15ull);
    z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ull; z = (z ^ (z >> 27)) * 0x94D049BB133111EBull; return z ^ (z >> 31);
}
static double unif(uint64_t *s) { return ((rnd(s) >> 11) + 0.5) * 0x1p-53; }
static void shuffle(int *p, int n, uint64_t *s) { for (int i = n - 1; i > 0; i--) { int j = rnd(s) % (i + 1), x = p[i]; p[i] = p[j]; p[j] = x; } }
static void sleep_until(double t) {
    struct timespec ts = { (time_t)t, (long)((t - (time_t)t) * 1e9) };
    while (clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &ts, NULL) == EINTR) {}
}

static void put(Acc *a, double s) {
    uint64_t v = s > 0 ? (uint64_t)(s * 1e9) : 0; int i = (int)v;
    if (v >= (1u << (SUB + 1))) { int sh = 63 - __builtin_clzll(v) - SUB; i = (sh << SUB) + (int)(v >> sh); }
    a->h[i]++; a->n++; a->sum += s; if (s > a->max) a->max = s;
}
static double pct(const Acc *a, double p) { /* milliseconds, the middle of the bucket */
    if (!a->n) return 0;
    uint64_t want = (uint64_t)ceil(p * a->n), c = 0; int i = 0;
    for (; i < HN; i++) if ((c += a->h[i]) >= want) break;
    double lo = i, w = 1; if (i >= (1 << (SUB + 1))) { int sh = (i >> SUB) - 1; lo = (double)((uint64_t)((i & 127) + 128) << sh); w = (double)(1ull << sh); }
    double v = (lo + w / 2) * 1e-6; return v > a->max * 1e3 ? a->max * 1e3 : v;
}
static void merge(Acc *d, const Acc *s) {
    d->n += s->n; d->shorts += s->shorts; d->rn += s->rn; d->unserved += s->unserved; d->hits += s->hits; d->hits2 += s->hits2;
    d->sum += s->sum; if (s->max > d->max) d->max = s->max; for (int i = 0; i < HN; i++) d->h[i] += s->h[i];
}
static int acc_json(char *b, size_t n, const Acc *a) {
    double m = a->rn ? a->hits / a->rn : -1, var = a->rn > 1 ? (a->hits2 / a->rn - m * m) / a->rn : 0;
    return snprintf(b, n, "\"queries\":%llu,\"mean_ms\":%.4f,\"p50_ms\":%.4f,\"p95_ms\":%.4f,\"p99_ms\":%.4f,\"p999_ms\":%.4f,\"max_ms\":%.3f,"
        "\"recall\":%.5f,\"recall_se\":%.6f,\"recall_n\":%llu,\"short\":%llu,\"unserved\":%llu", (unsigned long long)a->n,
        a->n ? a->sum * 1e3 / a->n : 0, pct(a, .5), pct(a, .95), pct(a, .99), pct(a, .999), a->max * 1e3, m, var > 0 ? sqrt(var) : 0,
        (unsigned long long)a->rn, (unsigned long long)a->shorts, (unsigned long long)a->unserved);
}

static void log_err(int me, const char *what, const char *msg) {
    if (!out || atomic_fetch_add(&nerrlog, 1) >= 200) return;
    char m[200]; int j = 0;
    for (const char *p = msg; *p && j < 198; p++) m[j++] = (*p == '"' || *p == '\\' || (unsigned char)*p < 32) ? ' ' : *p;
    m[j] = 0;
    pthread_mutex_lock(&omu);
    fprintf(out, "{\"what\":\"error\",\"t\":%.3f,\"thread\":%d,\"at\":\"%s\",\"error\":\"%s\"}\n", epoch0 + now(), me, what, m); fflush(out);
    pthread_mutex_unlock(&omu);
}
static void answered(double t) {
    double p = atomic_exchange(&last_ok, t);
    if (p > 0 && t - p > gap_ms * 1e-3) {
        atomic_fetch_add(&gaps, 1);
        pthread_mutex_lock(&omu);
        if (t - p > max_gap) max_gap = t - p;
        if (out) { fprintf(out, "{\"what\":\"gap\",\"from\":%.3f,\"to\":%.3f,\"gap_s\":%.3f}\n", epoch0 + p, epoch0 + t, t - p); fflush(out); }
        pthread_mutex_unlock(&omu);
    }
}

/* ---------------------------------------------------------------- Postgres */
static int pg_open(Th *w, int d) {
    PGconn *c = w->c[d] = PQconnectdb(dsn[d]); PGresult *r; char q[80]; const char *at = "connect";
    if (PQstatus(c) != CONNECTION_OK) goto bad;
    for (int i = 0; i < nsets; i++) { r = PQexec(c, sets[i]); ExecStatusType s = PQresultStatus(r); PQclear(r); at = sets[i]; if (s != PGRES_COMMAND_OK) goto bad; }
    at = "type"; snprintf(q, sizeof q, "SELECT '%s'::regtype::oid", vtype); r = PQexec(c, q);
    if (PQresultStatus(r) != PGRES_TUPLES_OK) { PQclear(r); goto bad; }
    Oid ty[2] = { (Oid)strtoul(PQgetvalue(r, 0, 0), NULL, 10), 23 }; PQclear(r);
    for (int i = 0; i < ns; i++) {
        at = "prepare"; snprintf(q, sizeof q, "q%d", i); r = PQprepare(c, q, st[i].sql, st[i].zipf ? 2 : 1, ty);
        ExecStatusType s = PQresultStatus(r); PQclear(r); if (s != PGRES_COMMAND_OK) goto bad;
    }
    return 1;
bad:
    if (!keep) die(at, PQerrorMessage(c));
    log_err(w->id, at, PQerrorMessage(c)); PQfinish(c); w->c[d] = NULL; return 0;
}
/* the rows of statement s for query q: ids into ids[], how many, or -1 on an error */
static int pg_query(Th *w, int s, int q, int32_t z, int64_t *ids) {
    char name[16]; snprintf(name, sizeof name, "q%d", s);
    int32_t zb = (int32_t)htonl((uint32_t)z); const char *v[2] = { pv + (size_t)q * plen, (char *)&zb };
    int len[2] = { plen, 4 }, fmt[2] = { 1, 1 }, np = st[s].zipf ? 2 : 1, first = scatter ? 0 : w->id % nd, lastd = scatter ? nd : first + 1, n = 0;
    double dist[MAXK + 1];
    for (int d = first; d < lastd; d++) if (!w->c[d]) { if (!pg_open(w, d)) return -1; w->reconnects++; }
    for (int d = first; d < lastd; d++) if (!PQsendQueryPrepared(w->c[d], name, np, v, len, fmt, 1)) goto bad;
    for (int d = first; d < lastd; d++) {
        PGresult *r, *got = NULL;
        while ((r = PQgetResult(w->c[d]))) { if (got) PQclear(got); got = r; }
        if (PQresultStatus(got) != PGRES_TUPLES_OK) { PQclear(got); goto bad; }
        for (int i = 0; i < PQntuples(got); i++) {
            int64_t id; const char *p = PQgetvalue(got, i, 0);
            if (PQgetlength(got, i, 0) == 4) { uint32_t u; memcpy(&u, p, 4); id = (int32_t)ntohl(u); } else { uint64_t u; memcpy(&u, p, 8); id = (int64_t)be64toh(u); }
            if (!scatter) { if (n < MAXK) ids[n++] = id; continue; }
            uint64_t u; double x; memcpy(&u, PQgetvalue(got, i, 1), 8); u = be64toh(u); memcpy(&x, &u, 8);
            int j = n < st[s].k ? n++ : n; if (j == n && x >= dist[n - 1]) continue; /* insertion into the k nearest so far */
            if (j == n) j = n - 1;
            for (; j > 0 && dist[j - 1] > x; j--) { dist[j] = dist[j - 1]; ids[j] = ids[j - 1]; }
            dist[j] = x; ids[j] = id;
        }
        PQclear(got);
    }
    return n;
bad:
    for (int d = first; d < lastd; d++) if (w->c[d]) { /* (every connection may have an unread answer: start again) */
        const char *m = PQerrorMessage(w->c[d]);
        if (*m) { if (!keep) die("query", m); log_err(w->id, "query", m); }
        PQfinish(w->c[d]); w->c[d] = NULL;
    }
    return -1;
}

/* ---------------------------------------------------------------- Qdrant: one gRPC call at a time on an HTTP/2 connection.
 * Enough of RFC 9113 for unary calls: our requests fit one frame, headers go out as literals, the server is told not to
 * use a dynamic header table, and an answer counts as good if it carries a whole gRPC message. */
static int wr(H2 *h, const void *p, size_t n) { const char *b = p; while (n) { ssize_t k = send(h->fd, b, n, MSG_NOSIGNAL); if (k <= 0) return 0; b += k; n -= k; } return 1; }
static int rd(H2 *h, void *p, size_t n) { char *b = p; while (n) { ssize_t k = recv(h->fd, b, n, 0); if (k <= 0) return 0; b += k; n -= k; } return 1; }
static void fh(unsigned char *b, uint32_t len, int type, int flags, uint32_t sid) { b[0] = len >> 16; b[1] = len >> 8; b[2] = len; b[3] = type; b[4] = flags; sid = htonl(sid); memcpy(b + 5, &sid, 4); }
static int h2_open(Th *w) {
    H2 *h = &w->h2; char host[256]; snprintf(host, sizeof host, "%s", qhost); char *colon = strrchr(host, ':'); if (!colon) die("--qdrant", "wants HOST:PORT"); *colon = 0;
    struct addrinfo hint = { .ai_socktype = SOCK_STREAM }, *a; int one = 1, ms = 3000;
    if (getaddrinfo(host, colon + 1, &hint, &a)) die("getaddrinfo", host);
    h->fd = socket(a->ai_family, SOCK_STREAM, 0); setsockopt(h->fd, IPPROTO_TCP, TCP_NODELAY, &one, 4); setsockopt(h->fd, IPPROTO_TCP, TCP_USER_TIMEOUT, &ms, 4);
    int r = connect(h->fd, a->ai_addr, a->ai_addrlen); freeaddrinfo(a);
    unsigned char b[9 + 12 + 13], u[4] = { 0x3f, 0, 0, 0 };
    fh(b, 12, 4, 0, 0); memcpy(b + 9, "\0\1\0\0\0\0" "\0\2\0\0\0\0", 12); /* header table 0, no push */
    fh(b + 21, 4, 8, 0, 0); memcpy(b + 30, u, 4);                            /* a wide window for answers */
    h->cwin = 65535; h->sid = 1; h->eaten = 0;
    if (r || !wr(h, "PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n", 24) || !wr(h, b, 34)) {
        if (!keep) die("qdrant connect", strerror(errno));
        log_err(w->id, "connect", strerror(errno)); close(h->fd); h->fd = -1; return 0;
    }
    return 1;
}
static size_t pbv(char *b, uint64_t v) { size_t n = 0; do { b[n] = (v & 127) | (v > 127 ? 128 : 0); v >>= 7; n++; } while (v); return n; }
static size_t pbl(char *b, int field, const void *p, size_t n) { size_t k = pbv(b, field << 3 | 2); k += pbv(b + k, n); if (p) { memcpy(b + k, p, n); k += n; } return k; }
static size_t lit(char *b, const char *k, const char *v) { size_t a = strlen(k), c = strlen(v); b[0] = 0; b[1] = a; memcpy(b + 2, k, a); b[2 + a] = c; memcpy(b + 3 + a, v, c); return 3 + a + c; }
static uint64_t gv(const unsigned char **p, const unsigned char *e) { uint64_t v = 0; int s = 0; while (*p < e) { unsigned char c = *(*p)++; v |= (uint64_t)(c & 127) << s; s += 7; if (!(c & 128)) break; } return v; }
/* the point ids in a QueryResponse: result = 1 { id = 1 { num = 1 } } */
static int pb_ids(const unsigned char *p, const unsigned char *e, int depth, int64_t *ids, int n) {
    while (p < e) {
        uint64_t t = gv(&p, e); int f = t >> 3, wt = t & 7;
        if (wt == 0) { uint64_t v = gv(&p, e); if (depth == 2 && f == 1 && n < MAXK) ids[n++] = (int64_t)v; }
        else if (wt == 1) p += 8;
        else if (wt == 5) p += 4;
        else { uint64_t l = gv(&p, e); if (l > (uint64_t)(e - p)) return n; if (f == 1 && depth < 2) n = pb_ids(p, p + l, depth + 1, ids, n); p += l; }
    }
    return n;
}
static int qd_query(Th *w, int q, int64_t *ids) {
    H2 *h = &w->h2;
    if (h->fd < 0) { if (!h2_open(w)) return -1; w->reconnects++; }
    if (w->reqcap < (size_t)dim * 4 + 1024) { w->reqcap = (size_t)dim * 4 + 1024; w->req = realloc(w->req, w->reqcap); }
    /* QueryPoints { collection_name = 1, query = 3 { nearest = 1 { dense = 2 { data = 1 } } }, params = 6, limit = 8 }, inside out */
    char hd[512], *b = w->req, t[64], par[64], qp[32]; size_t vb = (size_t)dim * 4, n = 0, np = 0, nqp = 0;
    size_t a1 = pbl(t, 1, NULL, vb) + vb, a2 = pbl(t, 2, NULL, a1) + a1, a3 = pbl(t, 1, NULL, a2) + a2;
    b += 14; /* room for the frame header and the gRPC prefix */
    n += pbl(b, 1, coll, strlen(coll)); n += pbl(b + n, 3, NULL, a3); n += pbl(b + n, 1, NULL, a2); n += pbl(b + n, 2, NULL, a1); n += pbl(b + n, 1, qv + (size_t)q * dim, vb);
    if (ef > 0) { par[np++] = 1 << 3; np += pbv(par + np, ef); }
    if (ef < 0) { par[np++] = 2 << 3; par[np++] = 1; }
    if (oversampling > 0) { qp[nqp++] = 2 << 3; qp[nqp++] = 1; qp[nqp++] = 3 << 3 | 1; memcpy(qp + nqp, &oversampling, 8); nqp += 8; np += pbl(par + np, 3, qp, nqp); }
    if (np) n += pbl(b + n, 6, par, np);
    b[n++] = 8 << 3; n += pbv(b + n, glimit);
    if (n + 5 > 16384) die("qdrant", "the request does not fit one HTTP/2 frame");
    size_t m = 9; m += lit(hd + m, ":method", "POST"); m += lit(hd + m, ":scheme", "http"); m += lit(hd + m, ":path", "/qdrant.Points/Query"); m += lit(hd + m, ":authority", qhost);
    m += lit(hd + m, "content-type", "application/grpc"); m += lit(hd + m, "te", "trailers");
    fh((unsigned char *)hd, m - 9, 1, 4, h->sid); fh((unsigned char *)w->req, n + 5, 0, 1, h->sid);
    w->req[9] = 0; uint32_t bl = htonl((uint32_t)n); memcpy(w->req + 10, &bl, 4);
    size_t got = 0; int sent = 0, res = -1; const char *why = "connection closed";
    if (!wr(h, hd, m)) goto bad;
    for (;;) {
        if (!sent && h->cwin >= (int64_t)n + 5) { if (!wr(h, w->req, n + 14)) goto bad; h->cwin -= n + 5; sent = 1; }
        unsigned char f[9]; if (!rd(h, f, 9)) goto bad;
        size_t len = (size_t)f[0] << 16 | f[1] << 8 | f[2]; uint32_t sid; memcpy(&sid, f + 5, 4); sid = ntohl(sid) & 0x7fffffff;
        if (got + len > h->cap) { h->cap = (got + len) * 2; h->buf = realloc(h->buf, h->cap); }
        char *p = h->buf + got; if (!rd(h, p, len)) goto bad;
        if (f[3] == 0 && sid == h->sid) { size_t pad = f[4] & 8 ? (unsigned char)p[0] + 1 : 0; if (pad) memmove(p, p + 1, len - pad); got += len - pad; }
        else if (f[3] == 4 && !(f[4] & 1)) { unsigned char ack[9]; fh(ack, 0, 4, 1, 0); if (!wr(h, ack, 9)) goto bad; }
        else if (f[3] == 6 && !(f[4] & 1)) { unsigned char pg[17]; fh(pg, 8, 6, 1, 0); memcpy(pg + 9, p, 8); if (!wr(h, pg, 17)) goto bad; }
        else if (f[3] == 8 && sid == 0) { uint32_t u; memcpy(&u, p, 4); h->cwin += ntohl(u) & 0x7fffffff; }
        else if (f[3] == 7) { why = "GOAWAY"; goto bad; }
        else if (f[3] == 3 && sid == h->sid) { why = "stream reset"; goto bad; }
        if (f[3] == 0) h->eaten += len;
        if (h->eaten > 1 << 20) { unsigned char u[13]; fh(u, 4, 8, 0, 0); uint32_t v = htonl((uint32_t)h->eaten); memcpy(u + 9, &v, 4); if (!wr(h, u, 13)) goto bad; h->eaten = 0; }
        if (sid == h->sid && (f[3] == 0 || f[3] == 1) && (f[4] & 1)) break;
    }
    if (got >= 5) { uint32_t l; memcpy(&l, h->buf + 1, 4); l = ntohl(l); if (got >= 5 + (size_t)l) res = pb_ids((unsigned char *)h->buf + 5, (unsigned char *)h->buf + 5 + l, 0, ids, 0); }
    if (res < 0) { why = "the server answered with an error (no message)"; goto bad; }
    h->sid += 2; if (h->sid > 0x7ffffff0) { close(h->fd); h->fd = -1; }
    return res;
bad:
    if (!keep) die("qdrant query", why);
    log_err(w->id, "query", why); close(h->fd); h->fd = -1; return -1;
}

/* ---------------------------------------------------------------- a thread */
static void score(Acc *a, int q, const int64_t *ids, int n, int k) {
    int lim = k < tk ? k : tk, hit = 0;
    for (int i = 0; i < n && i < k; i++) for (int j = 0; j < lim; j++) if (truth[(size_t)q * tk + j] == ids[i]) { hit++; break; }
    double r = (double)hit / lim; a->rn++; a->hits += r; a->hits2 += r * r;
}
static void *run(void *arg) {
    Th *w = arg; int64_t ids[MAXK];
    w->perm = malloc(sizeof(int) * nq); for (int i = 0; i < nq; i++) w->perm[i] = i;
    shuffle(w->perm, nq, &w->rng); w->h2.fd = -1;
    if (qhost) h2_open(w); else for (int d = scatter ? 0 : w->id % nd; d < (scatter ? nd : w->id % nd + 1); d++) pg_open(w, d);
    pthread_barrier_wait(&ready); pthread_barrier_wait(&ready); /* all connected; the main thread has set the clock */
    for (;;) {
        int q, s = 0; double due;
        if (once) { int i = atomic_fetch_add(&once_at, 1); if (i >= nq) break; q = once_perm[i]; due = now(); }
        else {
            if (rate > 0) {
                pthread_mutex_lock(&smu); due = next_due; next_due += -log(unif(&w->rng)) / rate; pthread_mutex_unlock(&smu);
                if (due >= t_end) break;
                double t = now(); if (due > t) sleep_until(due);
                if (t > t_end + 5) { /* overloaded: the queue did not drain in 5 s; count the arrival, with the wait so far */
                    pthread_mutex_lock(&w->mu); if (due >= t_meas) { put(&w->total[0], t - due); put(&w->win, t - due); w->total[0].unserved++; w->win.unserved++; } pthread_mutex_unlock(&w->mu); continue;
                }
            } else if ((due = now()) >= t_end) break;
            q = w->perm[w->at]; if (++w->at == nq) { w->at = 0; shuffle(w->perm, nq, &w->rng); }
            if (ns > 1) { double x = unif(&w->rng); while (s < ns - 1 && x >= st[s].w) x -= st[s++].w; }
        }
        int32_t z = 0; if (st[s].zipf) { double x = unif(&w->rng); int lo = 0, hi = zn - 1; while (lo < hi) { int m = (lo + hi) / 2; if (zcdf[m] < x) lo = m + 1; else hi = m; } z = lo + 1; }
        int n;
        while ((n = qhost ? qd_query(w, q, ids) : pg_query(w, s, q, z, ids)) < 0) {
            pthread_mutex_lock(&w->mu); w->err++; w->werr++; pthread_mutex_unlock(&w->mu);
            if (now() > t_end + 5) break;
            usleep(50000);
        }
        double t = now(); if (n >= 0) answered(t);
        /* (open loop: by arrival, whenever answered. Closed loop: by the time of the answer, so that queries over seconds is the rate) */
        if (!once && (rate > 0 ? due < t_meas : (t < t_meas || t >= t_end))) continue;
        pthread_mutex_lock(&w->mu);
        put(&w->total[s], t - due); put(&w->win, t - due);
        if (n < 0) { w->total[s].unserved++; w->win.unserved++; }
        else { if (n < st[s].k) { w->total[s].shorts++; w->win.shorts++; } if (truth && !st[s].zipf) { score(&w->total[s], q, ids, n, st[s].k); score(&w->win, q, ids, n, st[s].k); } }
        pthread_mutex_unlock(&w->mu);
    }
    atomic_fetch_sub(&live, 1); return NULL;
}

static void windows(double t0, double t1, uint64_t *cum) {
    static Acc a; memset(&a, 0, sizeof a); uint64_t e = 0; char b[600];
    for (int i = 0; i < nth; i++) { pthread_mutex_lock(&th[i].mu); merge(&a, &th[i].win); e += th[i].werr; memset(&th[i].win, 0, sizeof(Acc)); th[i].werr = 0; pthread_mutex_unlock(&th[i].mu); }
    *cum += a.n; if (!out) return;
    acc_json(b, sizeof b, &a); pthread_mutex_lock(&omu);
    fprintf(out, "{\"what\":\"window\",\"t\":%.3f,\"seconds\":%.3f,%s,\"errors\":%llu}\n", epoch0 + t1, t1 - t0, b, (unsigned long long)e); fflush(out);
    pthread_mutex_unlock(&omu);
}

int main(int ac, char **av) {
    static struct option lo[] = { {"scatter", 0, 0, 1}, {"type", 1, 0, 2}, {"once", 0, 0, 3}, {"keep", 0, 0, 4}, {"window", 1, 0, 5}, {"gap", 1, 0, 6}, {"seed", 1, 0, 7},
        {"qdrant", 1, 0, 8}, {"collection", 1, 0, 9}, {"limit", 1, 0, 10}, {"ef", 1, 0, 11}, {"oversampling", 1, 0, 12}, {0} };
    int o;
    while ((o = getopt_long(ac, av, "d:s:S:z:T:K:q:D:n:t:w:r:o:", lo, NULL)) != -1) switch (o) {
        case 'd': if (nd < MAXD) dsn[nd++] = optarg; break;
        case 's': { if (ns == MAXS) die("-s", "too many"); char *e, *f; st[ns].w = strtod(optarg, &e); if (*e != ':') die("-s", "wants W:K:SQL"); st[ns].k = strtol(e + 1, &f, 10); if (*f != ':' || st[ns].k < 1 || st[ns].k > MAXK) die("-s", "wants W:K:SQL");
            st[ns].sql = f + 1; st[ns].zipf = strstr(f, "$2") != NULL; ns++; break; }
        case 'S': if (nsets < 32) sets[nsets++] = optarg; break;
        case 'z': { char *e; zn = strtol(optarg, &e, 10); if (*e == ':') ztheta = atof(e + 1); break; }
        case 'T': tfile = optarg; break; case 'K': tk = atoi(optarg); break;
        case 'q': qfile = optarg; break; case 'D': dim = atoi(optarg); break;
        case 'n': nth = atoi(optarg); break; case 't': secs = atof(optarg); break; case 'w': warm = atof(optarg); break;
        case 'r': rate = atof(optarg); break; case 'o': outfile = optarg; break;
        case 1: scatter = 1; break; case 2: vtype = optarg; break; case 3: once = 1; break; case 4: keep = 1; break;
        case 5: window = atof(optarg); break; case 6: gap_ms = atof(optarg); break; case 7: seed = strtoull(optarg, NULL, 10); break;
        case 8: qhost = optarg; break; case 9: coll = optarg; break; case 10: glimit = atoi(optarg); break;
        case 11: ef = atoi(optarg); break; case 12: oversampling = atof(optarg); break;
        default: return 2;
    }
    if (qhost) { if (!coll) die("--qdrant", "wants --collection"); st[0] = (Stmt){ 1, glimit, 0, "" }; ns = 1; }
    if (!qfile || dim < 1 || nth < 1 || (!qhost && (!nd || !ns)) || window <= 0) die("usage", "see the top of loadgen.c");
    int half = !strcmp(vtype, "halfvec"); FILE *f = fopen(qfile, "rb"); if (!f) die(qfile, strerror(errno));
    fseek(f, 0, SEEK_END); nq = ftell(f) / 4 / dim; rewind(f); if (nq < 1) die(qfile, "no queries");
    qv = malloc((size_t)nq * dim * 4); if (fread(qv, 4 * dim, nq, f) != (size_t)nq) die(qfile, "short"); fclose(f);
    if (tfile) { if (tk < 1) die("-T", "wants -K"); f = fopen(tfile, "rb"); truth = malloc((size_t)nq * tk * 4); if (!f || fread(truth, 4 * tk, nq, f) != (size_t)nq) die(tfile, "short, or not there"); fclose(f); }
    plen = 4 + dim * (half ? 2 : 4); pv = malloc((size_t)nq * plen); /* pgvector's binary form: int16 dim, int16 0, the values, all big-endian */
    for (int q = 0; q < nq; q++) {
        char *b = pv + (size_t)q * plen; uint16_t d = htons(dim), zz = 0; memcpy(b, &d, 2); memcpy(b + 2, &zz, 2);
        for (int j = 0; j < dim; j++) {
            float x = qv[(size_t)q * dim + j];
            if (half) { _Float16 y = x; uint16_t u; memcpy(&u, &y, 2); u = htons(u); memcpy(b + 4 + 2 * j, &u, 2); } else { uint32_t u; memcpy(&u, &x, 4); u = htonl(u); memcpy(b + 4 + 4 * j, &u, 4); }
        }
    }
    double tw = 0; for (int i = 0; i < ns; i++) { tw += st[i].w; if (st[i].zipf && !zn) die("$2", "wants -z"); }
    for (int i = 0; i < ns; i++) st[i].w /= tw;
    if (zn) { zcdf = malloc(sizeof(double) * zn); double c = 0; for (int i = 0; i < zn; i++) zcdf[i] = c += pow(i + 1, -ztheta); for (int i = 0; i < zn; i++) zcdf[i] /= c; }
    if (once) { once_perm = malloc(sizeof(int) * nq); for (int i = 0; i < nq; i++) once_perm[i] = i; shuffle(once_perm, nq, &seed); }
    if (outfile && !(out = fopen(outfile, "a"))) die(outfile, strerror(errno));
    struct timespec rt; clock_gettime(CLOCK_REALTIME, &rt); epoch0 = rt.tv_sec + rt.tv_nsec * 1e-9 - now();
    th = calloc(nth, sizeof(Th)); pthread_barrier_init(&ready, NULL, nth + 1); live = nth;
    t_start = now(); t_meas = t_end = 1e300; /* (until every thread has connected) */
    for (int i = 0; i < nth; i++) { th[i].id = i; th[i].rng = seed * 1000003 + i * 7919 + 17; pthread_mutex_init(&th[i].mu, NULL); if (pthread_create(&th[i].t, NULL, run, &th[i])) die("pthread_create", strerror(errno)); }
    pthread_barrier_wait(&ready); t_start = next_due = now() + 0.01; t_meas = once ? t_start : t_start + warm; t_end = once ? 1e300 : t_meas + secs; pthread_barrier_wait(&ready);
    sleep_until(t_meas); struct rusage u0, u1; getrusage(RUSAGE_SELF, &u0); printf("#begin\n"); fflush(stdout);
    double w0 = t_meas, e; uint64_t cum = 0;
    while (live > 0) { /* (a gap still open at a window's end shows as a window with no answers) */
        double w1 = w0 + window; if (!once && w0 < t_end && w1 > t_end) w1 = t_end;
        while (live > 0 && now() < w1) sleep_until(fmin(w1, now() + 0.02));
        e = now(); windows(w0, live > 0 ? w1 : e, &cum); w0 = live > 0 ? w1 : e;
    }
    e = now(); getrusage(RUSAGE_SELF, &u1); printf("#end\n");
    double p = atomic_load(&last_ok); if (p > 0 && !once && t_end - p > gap_ms * 1e-3) answered(t_end); /* (service never came back) */
    static Acc all; uint64_t err = 0, rec = 0; char b[600];
    for (int i = 0; i < nth; i++) { pthread_join(th[i].t, NULL); for (int s = 0; s < ns; s++) merge(&all, &th[i].total[s]); err += th[i].err; rec += th[i].reconnects; }
    double cpu = (u1.ru_utime.tv_sec - u0.ru_utime.tv_sec + u1.ru_stime.tv_sec - u0.ru_stime.tv_sec) + (u1.ru_utime.tv_usec - u0.ru_utime.tv_usec + u1.ru_stime.tv_usec - u0.ru_stime.tv_usec) * 1e-6;
    double span = once ? e - t_meas : secs; acc_json(b, sizeof b, &all);
    printf("{\"mode\":\"%s\",\"clients\":%d,\"rate\":%.2f,\"seconds\":%.3f,\"qps\":%.2f,%s,\"errors\":%llu,\"reconnects\":%llu,\"gaps\":%llu,\"max_gap_s\":%.3f,\"cli_cpu_ms\":%.4f,\"cli_cores\":%.2f",
        once ? "once" : rate > 0 ? "open" : "closed", nth, rate, span, (all.n - all.unserved) / span, b, (unsigned long long)err, (unsigned long long)rec, (unsigned long long)gaps, max_gap, all.n ? cpu * 1e3 / all.n : 0, cpu / (e - t_meas));
    if (ns > 1) { printf(",\"statements\":["); for (int s = 0; s < ns; s++) { static Acc a; memset(&a, 0, sizeof a); for (int i = 0; i < nth; i++) merge(&a, &th[i].total[s]); acc_json(b, sizeof b, &a); printf("%s{\"limit\":%d,%s}", s ? "," : "", st[s].k, b); } printf("]"); }
    printf("}\n"); return 0;
}
