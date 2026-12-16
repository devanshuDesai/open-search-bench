"""The shipped analyzers (bitbm25 write-path plan, Task 5; I17): every tokenizer a release build
has, as three forms of one analyzer, and the corpus its single-row rows are written in.

- `inventory_form`: the bare text form in bitbm25's `tests/analysis.rs::every_tokenizer()` (the
  engine's inventory under the release features: every analysis feature but lindera-zh);
- `sql_options`: the `WITH` options that select it (pg/src/options.rs's option names);
- `effective_form`: what `bitbm25.index_info` reports as field 0's analyzer for an index with those
  options: the form with case, accents and maxtoken always written (options.rs's text form).

`tests/test_writepath.py` checks the first against the engine's file and the other two against
options.rs; Task 5 Step 4's smoke checks the third against a live index.
"""

from dataclasses import dataclass

DEFAULTS = " case=fold accents=fold maxtoken=256"


@dataclass(frozen=True)
class Analyzer:
    name: str
    inventory_form: str
    sql_options: str
    effective_form: str
    corpus: str  # writepath_rows.CORPORA: the language its rows are in


def _a(name: str, form: str, sql: str, corpus: str) -> Analyzer:
    return Analyzer(name, form, sql, form + DEFAULTS, corpus)


SHIPPED: list[Analyzer] = [
    _a("standard", "standard", "tokenizer = 'unicode'", "english"),
    _a("whitespace", "whitespace", "tokenizer = 'whitespace'", "english"),
    _a("simple", "simple", "tokenizer = 'simple'", "english"),
    _a("literal", "literal", "tokenizer = 'literal'", "english"),
    _a("regex", "regex regex=%5Cw%2B", "tokenizer = 'regex', regex_pattern = '\\w+'", "english"),
    _a("source_code", "source_code", "tokenizer = 'source_code'", "code"),
    _a("chinese_compatible", "chinese_compatible", "tokenizer = 'chinese_compatible'", "zh"),
    _a("ngram", "ngram ngram=1,3", "tokenizer = 'ngram', ngram_min = 1, ngram_max = 3", "english"),
    _a("edge_ngram", "edge_ngram ngram=2,4", "tokenizer = 'edge_ngram', ngram_min = 2, ngram_max = 4", "english"),
    _a("icu", "icu", "tokenizer = 'icu'", "english"),
    _a("jieba", "jieba", "tokenizer = 'jieba'", "zh"),
    _a("jieba_search_off", "jieba search_mode=off", "tokenizer = 'jieba', jieba_search_mode = off", "zh"),
    _a("chinese_compatible_t2s", "chinese_compatible convert=t2s", "tokenizer = 'chinese_compatible', chinese_convert = 't2s'", "zh"),
    _a("jieba_s2twp", "jieba convert=s2twp", "tokenizer = 'jieba', chinese_convert = 's2twp'", "zh"),
    _a("lindera_ja", "lindera_ja", "tokenizer = 'lindera_ja'", "ja"),
    _a("lindera_ja_nfkc_reading", "lindera_ja nfkc=on reading_form=on", "tokenizer = 'lindera_ja', lindera_nfkc = on, lindera_reading_form = on", "ja"),
    _a("lindera_ko", "lindera_ko", "tokenizer = 'lindera_ko'", "ko"),
]

BY_NAME = {a.name: a for a in SHIPPED}


def pick(n: int | None) -> list[Analyzer]:
    """The first `n` analyzers (all for None): `standard` and `whitespace` first, so a smoke run's
    two are the default analyzer and the plainest."""
    return SHIPPED if n is None else SHIPPED[:n]
