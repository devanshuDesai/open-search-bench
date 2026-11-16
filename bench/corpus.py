"""Datasets. Every corpus is normalized once here, so all engines and the oracle see identical tokens."""

import html
import pathlib
import re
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


def save(name: str, docs: list[str]) -> None:
    (DATA / name).mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table({"body": docs}), DATA / name / "corpus.parquet")


def load(name: str) -> list[str]:
    """Doc id = row number."""
    return pq.read_table(DATA / name / "corpus.parquet").column("body").to_pylist()
