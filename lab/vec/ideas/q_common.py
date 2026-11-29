"""Shared by the q_ ideas (what the partition should optimise). Not an idea itself.

The objective that paid: k-means minimises the distance from a row to its list's centroid; a query
pays for the distance from *itself* to the centroid of the list holding its neighbour. With rows
standing in for queries (row r wants its k nearest rows), that is

    sum over rows x of  w(x) * | m(x) - c(list of x) |^2,
    m(x) = mean of x and the rows that hold x among their k nearest,   w(x) = 1 + how many they are

i.e. weighted k-means on m, the centroids used as they are to route raw queries (`q2l`)."""
import faiss
import numpy as np

from a_baseline import nearest
from common import ROOT

CACHE = ROOT / "cohere-1m" / "q_cache"  # ponytail: one cache dir for both datasets, file names carry the dataset
faiss.omp_set_num_threads(5)  # shared laptop


def wanted(Y, graph, self_w=1.0):
    """(m, w): each row averaged with the rows that hold it among their neighbours, and its weight."""
    S = np.array(Y, dtype=np.float32)  # one copy, no transient
    S *= self_w
    for j in range(graph.shape[1]):  # a scatter-add per neighbour rank keeps the temporaries at one n x d
        np.add.at(S, graph[:, j], Y)
    w = self_w + np.bincount(graph.ravel(), minlength=len(Y))
    S /= w[:, None].astype(np.float32)
    return S, w.astype(np.float64)


def centroids(Y, assign, lists, weight=None):
    """The (weighted) mean of each list's rows; an empty list keeps a zero centroid."""
    w = np.ones(len(Y)) if weight is None else weight
    c = np.zeros((lists, Y.shape[1]), np.float64)
    np.add.at(c, assign, Y * w[:, None].astype(np.float32))
    return (c / np.maximum(np.bincount(assign, weights=w, minlength=lists), 1e-9)[:, None]).astype(np.float32)


def q2l(m, w, cent, rounds=3):
    """Lloyd's on the query-to-list objective, from the given centroids: (centroids, list of every row)."""
    for _ in range(rounds):
        assign = nearest(m, cent)[0][:, 0]
        new = centroids(m, assign, len(cent), w)
        empty = np.bincount(assign, minlength=len(cent)) == 0
        new[empty] = cent[empty]  # a list that lost its rows keeps its place
        cent = new
    return cent, nearest(m, cent)[0][:, 0].astype(np.int32)


def fanout(assign, graph):
    """Share of kNN edges whose two ends sit in different lists, and the mean number of lists a
    row's k neighbours span (the connectivity, lambda, of the hyperedge they form)."""
    a = np.sort(assign[graph], 1)
    return float((assign[graph] != assign[:, None]).mean()), float(1 + (np.diff(a, axis=1) != 0).sum(1).mean())
