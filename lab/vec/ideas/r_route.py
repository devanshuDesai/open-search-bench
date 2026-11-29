"""Finer lists and a cheaper way to rank them. One idea, configured by R_CFG (comma-separated key=value):

    lists   how many                         build  flat | hk (two-level)     fix  Lloyd rounds after it
    per     rows sampled per list for flat k-means (128 as the baseline; capped by the table)
    router  f32 | i8     every centroid, float32 or int8
            screen       every centroid on `leads` int8 coordinates, the best `shorts` on all 128
                         (leads=8+32,shorts=7000+1800 is a three-stage cascade)
            tree         `supers` float super-centroids; every int8 centroid of the best `open`
            graph        HNSW (M) over the int8 centroids, searched with ef = width
    width   lists returned per query; it must cover the probes the highest target needs

    R_CFG=lists=16000,per=64,router=graph,width=724 .venv/bin/python -I lab/vec/hill2.py r_route --note "..."

Charged per centroid compared: 3.0 float32, 0.75 int8, pro rata for a coordinate prefix; tree and graph
by the mean over the train queries. Inserts: a new row goes to its nearest centroid, found by the same
router; a list that outgrows its page is split in two (2-means) and the new centroid is added to the
table (and to the graph or its super). Nothing is rebuilt."""
import os

import faiss
import numpy as np

from a_baseline import kmeans, nearest, pack
from hill2 import RANK_F32, RANK_I8
from r_lib import dist, fill, partition, screen, screen_cost, to_i8, topk

CFG = dict(lists=16000, build="flat", fix=0, per=128, router="graph", width=0, leads="32", shorts="1800", supers=252, open=88, M=16)
for kv in filter(None, os.environ.get("R_CFG", "").split(",")):
    k, v = kv.split("=")
    CFG[k] = type(CFG[k])(v)


def ints(s):
    return [int(x) for x in str(s).split("+")]


def route(state, q):
    """(lists in probing order, centroids compared per query)."""
    c, w = CFG, state["width"]
    c8, q8 = to_i8(state["cent"], q)
    compared = np.full(len(q), len(c8))
    if c["router"] == "f32":
        return topk(dist(q, state["cent"]), w), compared
    if c["router"] == "i8":
        return topk(dist(q8, c8), w), compared
    if c["router"] == "screen":
        return screen(c8, q8, ints(c["leads"]), ints(c["shorts"]), w), compared
    if c["router"] == "tree":
        seen = np.zeros((len(q), len(state["sup"])), bool)
        np.put_along_axis(seen, topk(dist(q, state["sup"]), c["open"]), True, 1)
        D = np.where(seen[:, state["member"]], dist(q8, c8), np.inf)
        o = topk(D, w)
        hole, compared = np.isinf(np.take_along_axis(D, o, 1)), seen[:, state["member"]].sum(1)
    else:
        faiss.cvar.hnsw_stats.reset()
        o = state["graph"].search(q8, w)[1]
        hole, compared = o < 0, np.full(len(q), faiss.cvar.hnsw_stats.ndis / len(q))
    return fill(o, hole), compared


def prepare(env):
    c = CFG
    cent, assign = partition(env.Y, env.ds.name, c["lists"], c["build"], c["fix"], per=c["per"])
    L = len(cent)
    off, rows = pack(assign, L)
    state = dict(cent=cent, off=off, rows=rows, width=c["width"] or min(L, int(1.5 * L**0.75)))
    if c["router"] == "tree":
        state["sup"] = kmeans(cent, c["supers"])
        state["member"] = nearest(cent, state["sup"])[0][:, 0]
    if c["router"] == "graph":
        state["graph"] = g = faiss.IndexHNSWFlat(cent.shape[1], c["M"])
        g.hnsw.efConstruction = 200
        g.add(to_i8(cent, cent)[0])
        g.hnsw.efSearch = state["width"]
    compared = route(state, np.ascontiguousarray(env.train_queries()[:, : env.lead]))[1].mean()
    state["rank_cost"] = {"f32": RANK_F32 * L, "i8": RANK_I8 * L, "graph": RANK_I8 * compared,
                          "screen": screen_cost(L, cent.shape[1], ints(c["leads"]), ints(c["shorts"]), RANK_I8),
                          "tree": RANK_F32 * c["supers"] + RANK_I8 * compared}[c["router"]]
    return state


def order(env, state, qs):
    return route(state, np.ascontiguousarray(env.Q[qs, : env.lead]))[0]
