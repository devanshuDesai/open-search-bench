"""Datasets. Every corpus is normalized once here, so all engines and the oracle see identical tokens."""

import html
import pathlib
import re
import threading
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

DATA = pathlib.Path("data")
_NON_WORD = re.compile(r"[^a-z0-9]+")
_TAG = re.compile(r"<[^>]+>")
MAX_TOKEN = 39  # Tantivy and Lance drop tokens of 40+ bytes; dropping them here keeps every engine aligned


def normalize(text: str) -> str:
    """Lowercase, strip accents, keep only [a-z0-9] words separated by single spaces."""
    text = unicodedata.normalize("NFKD", text.lower()).encode("ascii", "ignore").decode()
    return " ".join(t for t in _NON_WORD.sub(" ", text).split() if len(t) <= MAX_TOKEN)


def synthetic(n_docs: int, seed: int = 0, vocab: int = 50_000) -> list[str]:
    """Zipf-distributed vocabulary with log-normal document lengths. Fast, offline, deterministic."""
    rng = np.random.default_rng(seed)
    p = 1 / np.arange(1, vocab + 1) ** 1.07
    lengths = np.clip(rng.lognormal(4.2, 0.6, n_docs).astype(int), 5, 2000)
    words = rng.choice(vocab, size=int(lengths.sum()), p=p / p.sum())
    bounds = np.concatenate([[0], np.cumsum(lengths)])
    return [" ".join(f"w{w}" for w in words[a:b]) for a, b in zip(bounds[:-1], bounds[1:])]


def stackexchange(site: str) -> list[str]:
    """Title + body of every post from an archive.org Stack Exchange dump, e.g. cooking.stackexchange.com."""
    raw = DATA / "raw" / site
    posts = raw / "Posts.xml"
    if not posts.exists():
        import py7zr

        raw.mkdir(parents=True, exist_ok=True)
        archive = raw / f"{site}.7z"
        urllib.request.urlretrieve(f"https://archive.org/download/stackexchange/{site}.7z", archive)
        with py7zr.SevenZipFile(archive) as z:
            z.extract(path=raw, targets=["Posts.xml"])
    docs = []
    for _, el in ET.iterparse(posts):
        if el.tag == "row":
            text = normalize(html.unescape(_TAG.sub(" ", f"{el.get('Title', '')} {el.get('Body', '')}")))
            if text:
                docs.append(text)
            el.clear()
    return docs


MSMARCO_URL = "https://msmarco.z22.web.core.windows.net/msmarcoranking/collectionandqueries.tar.gz"
MSMARCO_FILES = ("collection.tsv", "queries.dev.small.tsv")


def msmarco(limit: int) -> tuple[list[str], list[list[str]]]:
    """First `limit` MS MARCO passages, plus the ~7k real dev queries as distinct normalized terms."""
    import tarfile

    raw = DATA / "raw" / "msmarco"
    if not all((raw / f).exists() for f in MSMARCO_FILES):
        raw.mkdir(parents=True, exist_ok=True)
        archive = raw / "collectionandqueries.tar.gz"  # ~1 GB
        if not archive.exists():
            urllib.request.urlretrieve(MSMARCO_URL, archive)
        with tarfile.open(archive) as tf:
            for m in tf:
                name = m.name.rsplit("/", 1)[-1]
                if name in MSMARCO_FILES:
                    m.name = name
                    tf.extract(m, raw, filter="data")
    docs = []
    with open(raw / "collection.tsv", encoding="utf-8") as f:
        for line in f:
            if len(docs) == limit:
                break
            text = normalize(line.split("\t", 1)[1])
            if text:
                docs.append(text)
    queries = []
    with open(raw / "queries.dev.small.tsv", encoding="utf-8") as f:
        for line in f:
            terms = list(dict.fromkeys(normalize(line.split("\t", 1)[1]).split()))
            if terms:
                queries.append(terms)
    return docs, queries


PARADEDB_BUCKET = "https://paradedb-benchmark.s3.amazonaws.com"
PARADEDB_CORPORA = {"wikipedia": "datasets/wikipedia/v1/sampled/5m/csv/documents/data.csv.gz"}


def paradedb(name: str) -> tuple[list[str], list[list[str]]]:
    """A corpus from ParadeDB's benchmarker (github.com/paradedb/benchmarker), plus its query texts as
    normalized tokens in order. The same texts become their conjunction, disjunction and phrase queries."""
    import csv
    import gzip
    import json
    import sys

    raw = DATA / "raw" / f"paradedb-{name}"
    raw.mkdir(parents=True, exist_ok=True)
    corpus, queries = raw / "data.csv.gz", raw / "queries.json"
    if not corpus.exists():
        urllib.request.urlretrieve(f"{PARADEDB_BUCKET}/{PARADEDB_CORPORA[name]}", corpus)
    if not queries.exists():
        urllib.request.urlretrieve(f"{PARADEDB_BUCKET}/benchmarker/{name}/k6/queries.json", queries)
    csv.field_size_limit(sys.maxsize)
    docs = []
    with gzip.open(corpus, "rt", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            text = normalize(row["body"])
            if text:
                docs.append(text)
    texts = [normalize(r["text"]).split() for r in json.load(open(queries))["queries"]]
    return docs, [t for t in texts if t]


def subset(name: str, limit: int) -> tuple[list[str], list[list[str]]]:
    """The first `limit` docs of a prepared dataset, and its query texts (the phrase queries keep the words
    in order), so one large download gives corpora of several sizes for scaling runs."""
    import json

    docs = []
    for batch in pq.ParquetFile(DATA / name / "corpus.parquet").iter_batches(batch_size=65_536, columns=["body"]):
        docs.extend(batch.column(0).to_pylist()[: limit - len(docs)])
        if len(docs) == limit:
            break
    queries = (json.loads(line) for line in open(DATA / name / "queries.jsonl"))
    return docs, [q["terms"] for q in queries if q["kind"] == "phrase"]


def save(name: str, docs: list[str]) -> None:
    (DATA / name).mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table({"body": docs}), DATA / name / "corpus.parquet")


def load(name: str):
    """Doc id = row number. Corpora with a SQL oracle (over 1M docs) are streamed, not held in memory."""
    if (DATA / name / "oracle.duckdb").exists():
        return Streamed(name)
    return pq.read_table(DATA / name / "corpus.parquet").column("body").to_pylist()


class Streamed:
    """A corpus too large to hold next to an index: iterating streams it from Parquet, and indexing
    (only needed to verify a few results) reads single docs from the oracle's database."""

    def __init__(self, name: str):
        self.path, self.db = DATA / name / "corpus.parquet", DATA / name / "oracle.duckdb"
        self.n = pq.ParquetFile(self.path).metadata.num_rows
        self.con = None
        self.lock = threading.Lock()

    def __len__(self):
        return self.n

    def __iter__(self):
        for batch in pq.ParquetFile(self.path).iter_batches(batch_size=65_536, columns=["body"]):
            yield from batch.column(0).to_pylist()

    def __getitem__(self, i: int) -> str:
        import duckdb

        with self.lock:
            if self.con is None:
                self.con = duckdb.connect(str(self.db), read_only=True)
            return self.con.execute("SELECT body FROM docs WHERE id = ?", [int(i)]).fetchone()[0]
