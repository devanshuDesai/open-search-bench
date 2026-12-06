"""Query language's (bitbm25 wave 2, plan `2026-12-04-query-language.md`) workloads for the per-wave
gate (`bench/wave.py --modules bench.ql`): the TINQL shapes of its pgbench smoke (ledger: a phrase,
`NEAR/5`, a prefix, a fuzzy word; the term top 10 and count are the gate's own), top 10 and count,
over `fn_docs` (bench.functions': the gate's corpus with positions). Each query is built from the
gate's OR query by `tin`.
"""

from . import functions

TOP = "ORDER BY bitbm25.score(ctid) DESC LIMIT 10"
# the first five words of the query repeated past its end, so a two-word query has five too
WORDS = r"^(\S+) OR (\S+) OR (\S+) OR (\S+) OR (\S+) OR .*$"


def tin(shape: str, words: str = WORDS) -> str:
    """SQL for a TINQL query of `shape` (`\\1`..`\\5`: the words `words` captures) made from the
    query `%s`. Every function here is immutable: a custom plan sees a constant."""
    return f"regexp_replace(repeat(%s || ' OR ', 5), '{words}', '{shape}')"


def on_fn_docs(kind: str, shape: str, words: str = WORDS) -> str:
    """The top 10 (`kind` top10) or count of a TINQL shape over `fn_docs`."""
    if kind == "top10":
        return f"SELECT id FROM fn_docs WHERE body ==> {tin(shape, words)} {TOP}"
    return f"SELECT count(*) FROM fn_docs WHERE body ==> {tin(shape, words)}"


WAVE_WORKLOADS = [
    (f"ql/{name}/{kind}", on_fn_docs(kind, shape))
    for name, shape in (("phrase2", r'"\1 \2"'), ("near5", r"\1 NEAR/5 \2"), ("prefix", r"\1*"), ("fuzzy1", r"\1~1"))
    for kind in ("top10", "count")
]

WAVE_SETUP = functions.WAVE_SETUP  # fn_docs, once
