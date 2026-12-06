"""TINQL for the SQL oracle, written from pg_bitbm25's query-language spec
(docs/superpowers/specs/2026-12-03-query-language-design.md, revision 9: "Syntax", "Semantics",
the span table and the positional-filter formulas) and the query-shape spec
(2026-12-04-query-shape-design.md: boosts `^N`, a whole query's constant `^=c`, `AT LEAST n[%] OF`
and TIN's additive weights), sharing no code with the engine.

The analysis is the oracle tables' (`tokenizer = 'whitespace'`, case and accent folding on
lowercase ASCII words): a word is its lowercased self, unless the field's `Analysis` (stopwords,
`min_token_bytes`) drops it, as the analysis spec's pipeline does on both sides (a query word
removed by stopwords alone drops out; by anything else it matches nothing; inside a phrase a
dropped word only moves positions). Escapes are not read (NotImplementedError).
Spans are evaluated by brute force: every witness per the table, then the minimal ones.
"""

import math
import re
import struct
from collections import Counter
from dataclasses import dataclass
from itertools import combinations, permutations, product

U32 = 2**32 - 1
RESERVED = {"AND", "OR", "NOT", "TO", "IN", "WITHIN", "THEN", "NEAR", "ALL", "AT", "MATCHES", "CONTAINS", "ENCLOSES", "ENCLOSED", "OVERLAPPING", "BEFORE", "AFTER"}
STOP = set(' \t\n()[]"~^')


class TinqlError(ValueError):
    pass


# ---- lexer ----


@dataclass
class Tok:
    kind: str  # ( ) [ ] word kw phrase prox matches
    text: str = ""
    n: int = 0  # prox distance; phrase slop (-1 none)
    then: bool = False
    fuzzy: tuple | None = None  # (prefix, distance)
    boost: tuple | None = None  # a "boost" token: (factor, constant)


def _num(s: str) -> int:
    if not s.isdigit():
        raise TinqlError(f"expected a number, found {s!r}")
    v = int(s)
    if v > U32:
        raise TinqlError("tinql-number-out-of-range")
    return v


BOOST = re.compile(r"\^(=?)(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)")


def lex(text: str) -> list[Tok]:
    toks, i, depth = [], 0, []
    while i < len(text):
        c = text[i]
        if c == "^":
            # a boost touches what it boosts (a word, a phrase, ")" or "]") and its number
            m = BOOST.match(text, i)
            touches = i > 0 and not text[i - 1].isspace() and toks and toks[-1].kind in ("word", "phrase", ")", "]")
            if not m or not touches:
                raise TinqlError("tinql-syntax-error")
            v = float(m.group(2))
            f = struct.unpack("f", struct.pack("f", v))[0] if abs(v) < 1e30 else math.inf  # read as f32
            if not math.isfinite(f) or abs(f) > 10000:
                raise TinqlError("tinql-boost-out-of-range")
            i = m.end()
            if i < len(text) and not (text[i].isspace() or text[i] in ")]" or (text[i] == "," and depth and depth[-1] == "[")):
                raise TinqlError("tinql-syntax-error")
            toks.append(Tok("boost", boost=(f, m.group(1) == "=")))
        elif c.isspace():
            i += 1
        elif c in "()[]":
            toks.append(Tok(c))
            if c in "([":
                depth.append(c)
            elif depth:
                depth.pop()
            i += 1
        elif c == '"':
            j = text.index('"', i + 1)
            body, i = text[i + 1 : j], j + 1
            if not body.strip():
                raise TinqlError("tinql-empty")
            if "\\" in body:
                raise NotImplementedError("escapes")
            slop = -1
            m = re.match(r"~(\d+)", text[i:])
            if m:
                slop, i = _num(m.group(1)), i + m.end()
            toks.append(Tok("phrase", body, n=slop))
        else:
            j = i
            while j < len(text) and text[j] not in STOP:
                j += 1
            word, i = text[i:j], j
            if not word:  # a ~ or ^ no term or phrase took (a boost, a bare ~)
                raise TinqlError(f"unexpected {text[i]!r}")
            if "\\" in word:
                raise NotImplementedError("escapes")
            m = re.fullmatch(r"(THEN|NEAR)/(\d+)", word)
            if m:
                toks.append(Tok("prox", n=_num(m.group(2)), then=m.group(1) == "THEN"))
                continue
            if word in RESERVED or word in ("BY", "FIRST", "LAST", "MIDDLE", "WORDS", "LEAST", "OF"):
                toks.append(Tok("kw", word))
                if word == "MATCHES":
                    k = i
                    while k < len(text) and text[k].isspace():
                        k += 1
                    j, opened = k, 0
                    while j < len(text) and not text[j].isspace():
                        if text[j] in "([":
                            opened += 1
                        elif text[j] in ")]":
                            if opened == 0:
                                break
                            opened -= 1
                        j += 1
                    toks.append(Tok("matches", text[k:j]))
                    i = j
                continue
            fuzzy = None
            m = re.match(r"~(\d+)(?::(\d+))?", text[i:])
            if m and word:
                p, n = (m.group(1), m.group(2)) if m.group(2) else ("1", m.group(1))
                fuzzy, i = (_num(p), _num(n)), i + m.end()
            pieces = [word]
            if depth and depth[-1] == "[":  # list commas separate items unless between digits
                pieces = [p for p in re.split(r"(?<!\d),|,(?!\d)", word)]
            for k, p in enumerate(pieces):
                if p:
                    toks.append(Tok("word", p, fuzzy=fuzzy if k == len(pieces) - 1 else None))
    return toks


# ---- parser: the spec's grammar, to nested tuples ----


class Parser:
    def __init__(self, toks):
        self.t, self.i = toks, 0

    def peek(self, k=0):
        return self.t[self.i + k] if self.i + k < len(self.t) else None

    def kw(self, word, k=0):
        p = self.peek(k)
        return p is not None and p.kind == "kw" and p.text == word

    def take(self):
        self.i += 1
        return self.t[self.i - 1]

    def expect_kw(self, word):
        if not self.kw(word):
            raise TinqlError(f"expected {word}")
        self.take()

    def parse(self):
        if not self.t:
            return ("or", [])  # empty text matches nothing
        q = self.or_()
        if self.peek() is not None:
            raise TinqlError(f"unexpected {self.peek()}")
        return q

    def starts_primary(self):
        p = self.peek()
        return p is not None and (p.kind in ("(", "[", "phrase", "word") or (p.kind == "kw" and p.text in ("ALL", "AT", "MATCHES", "CONTAINS")))

    def or_(self, juxt=True):
        kids = [self.and_(juxt)]
        while self.kw("OR"):
            self.take()
            kids.append(self.and_(juxt))
        return kids[0] if len(kids) == 1 else ("or", kids)

    def and_(self, juxt):
        kids = [self.andnot()]
        while True:
            if self.kw("AND") and not self.kw("NOT", 1):
                self.take()
            elif not (juxt and self.starts_primary()):
                break
            kids.append(self.andnot())
        return kids[0] if len(kids) == 1 else ("and", kids)

    def andnot(self):
        pos, negs = self.posexpr(), []
        while self.kw("AND") and self.kw("NOT", 1):
            self.take(), self.take()
            negs.append(self.posexpr())
        return pos if not negs else ("andnot", pos, negs)

    def posexpr(self):
        x = self.relexpr()
        if self.kw("IN"):
            self.take()
            x = ("in", self.posfilter(), x)
        return x

    def posfilter(self):
        w = self.take().text
        if w == "WORDS":
            a = _num(self.take().text)
            self.expect_kw("TO")
            return ("words", a, _num(self.take().text))
        n = self.take().text
        if w == "MIDDLE":
            if not n.endswith("%"):
                raise TinqlError("MIDDLE takes N%")
            return ("middle_pct", _num(n[:-1]))
        if n.endswith("%"):
            return (w.lower() + "_pct", _num(n[:-1]))
        self.expect_kw("WORDS")
        return (w.lower() + "_words", _num(n))

    def relexpr(self):
        a = self.spanexpr()
        neg = self.kw("NOT") and self.peek(1) is not None and self.peek(1).text in ("ENCLOSES", "ENCLOSED", "OVERLAPPING")
        if neg:
            self.take()
        p = self.peek()
        if p is not None and p.kind == "kw" and p.text in ("ENCLOSES", "ENCLOSED", "OVERLAPPING", "BEFORE", "AFTER"):
            op = self.take().text
            if op == "ENCLOSED":
                self.expect_kw("BY")
            return ("rel", ("not " if neg else "") + op, a, self.spanexpr())
        if neg:
            raise TinqlError("NOT without a relation")
        return a

    def spanexpr(self):
        x = self.atomexpr()
        while self.peek() is not None and self.peek().kind == "prox":
            p = self.take()
            x = ("prox", p.then, p.n, x, self.atomexpr())
        return x

    def atomexpr(self):
        x = self.primary()
        if self.kw("WITHIN"):
            self.take()
            x = ("within", _num(self.take().text), x)
        return x

    def primary(self):
        x = self.base()
        p = self.peek()
        if p is not None and p.kind == "boost":
            self.take()
            f, constant = p.boost
            return ("constant" if constant else "boost", f, x)
        return x

    def base(self):
        if self.kw("AT") and self.kw("LEAST", 1):
            self.take(), self.take()
            n = self.take().text
            pct = n.endswith("%")
            n = _num(n[:-1] if pct else n)
            self.expect_kw("OF")
            if self.take().kind != "[":
                raise TinqlError("AT LEAST n OF needs a [list]")
            return ("atleast", pct, n, self.list_items())
        p = self.take()
        if p.kind == "(":
            x = self.or_()
            if self.take().kind != ")":
                raise TinqlError("expected )")
            return x
        if p.kind == "[":
            return ("list", False, self.list_items())
        if p.kind == "kw" and p.text == "ALL":
            self.expect_kw("OF")
            if self.take().kind != "[":
                raise TinqlError("expected [")
            return ("list", True, self.list_items())
        if p.kind == "kw" and p.text == "MATCHES":
            return ("matches", self.take().text)
        if p.kind == "kw" and p.text == "CONTAINS":
            return self.word(self.take())
        if p.kind == "phrase":
            return ("phrase", p.text, p.n)
        if p.kind == "word":
            return self.word(p)
        raise TinqlError(f"unexpected {p}")

    def list_items(self):
        items = []
        while self.peek() is not None and self.peek().kind != "]":
            items.append(self.or_(juxt=False))
        self.take()
        if not items:
            raise TinqlError("tinql-empty")
        return items

    def word(self, p):
        if self.kw("TO"):
            self.take()
            hi = self.take()
            return ("range", None if p.text == "*" else p.text.lower(), None if hi.text == "*" else hi.text.lower())
        if p.text == "*":
            return ("star",)
        return ("word", p.text, p.fuzzy)


def parse(text: str):
    return Parser(lex(text)).parse()


# ---- terms ----


def edits(a: str, b: str, swaps: bool) -> int:
    """Levenshtein distance, with a swap of neighbours costing 1 when `swaps` (else 2)."""
    d = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) + 1):
        d[i][0] = i
    for j in range(len(b) + 1):
        d[0][j] = j
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + (a[i - 1] != b[j - 1]))
            if swaps and i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[len(a)][len(b)]


def term_test(kind, arg, swaps: bool):
    """A predicate over stored terms."""
    if kind == "term":
        return lambda t: t == arg
    if kind == "wild":
        rx = re.compile("".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in arg), re.S)
        return lambda t: rx.fullmatch(t) is not None
    if kind == "regex":
        rx = re.compile(arg)
        return lambda t: rx.fullmatch(t) is not None
    if kind == "range":
        lo, hi = arg
        return lambda t: (lo is None or lo <= t) and (hi is None or t <= hi)
    if kind == "fuzzy":
        lit, p, n = arg
        lock = lit[: min(p, len(lit))]
        return lambda t: t.startswith(lock) and edits(lit[len(lock) :], t[len(lock) :], swaps) <= n
    raise ValueError(kind)


# ---- lowering ----
# booleans: ("and", [..]), ("or", [..]), ("andnot", pos, [negs]), ("slot", kind, arg), ("any",),
# ("span", span); spans: ("slot", kind, arg), ("or", [..]), ("ordered", [..]), ("unordered", [..]),
# ("gaps", lo, hi, s), ("maxwidth", w, s), ("window", f, s), ("rel", op, a, b), ("whole",)


@dataclass(frozen=True)
class Analysis:
    """The analysis options of a whitespace field the oracle models: words lowercased, then
    `stopwords`/`stopword_list` (folded words) and `min_token_bytes` drop tokens."""

    stop: frozenset = frozenset()
    min_bytes: int = 0

    def kept(self, word: str) -> str | None:
        """The word's term, or None when a filter drops it."""
        t = word.lower()
        return None if t in self.stop or len(t.encode()) < self.min_bytes else t


PLAIN = Analysis()


def place(elements: list, gaps: str, an: Analysis) -> list:
    """[(term, position)] as the index places them (the engine's `field_tokens`): a dropped token
    adds one to the next kept token's increment within its element; `collapse` moves each kept
    term one past the last, `preserve` by its increment, and 99 more before a later element."""
    out, last = [], -1
    for k, e in enumerate(elements):
        inc, first = 0, True
        for w in e.split():
            inc += 1
            t = an.kept(w)
            if t is None:
                continue
            last += 1 if gaps == "collapse" else inc + 99 if first and k > 0 else inc
            out.append((t, last))
            inc, first = 0, False
    return out


def _join(kids, kind):
    """None for no kids (all dropped out), the kid itself for one, `kind` of them for more."""
    kids = [k for k in kids if k is not None]
    return None if not kids else kids[0] if len(kids) == 1 else (kind, kids)


def _slot_of_word(node, an):
    """A word outside phrases: its slot; None when stopwords alone remove it (it drops out); match
    nothing ("or", []) when any other filter does. Patterns and fuzzy terms are literals: no filter
    applies to them."""
    _, text, fuzzy = node
    t = text.lower()
    if fuzzy is not None:
        return ("slot", "fuzzy", (t, fuzzy[0], fuzzy[1]))
    if "*" in t or "?" in t:
        return ("slot", "wild", t)
    if an.kept(t) is None:
        return None if t in an.stop and len(t.encode()) >= an.min_bytes else ("or", [])
    return ("slot", "term", t)


def _phrase(text, slop, an, gaps):
    """Elements and pinned gaps from the phrase text, then the spec's lowering. Each run of words
    is analyzed as one text and placed as the index places it; a pinned gap is the `_`s before the
    run's first element, then the distance between placed terms; a slot that drops out keeps the
    `_`s before it."""
    elems, pins, pending, i, run = [], [], 0, 0, []

    def flush():
        nonlocal pending
        last = None
        for t, p in place([" ".join(run)], gaps, an):
            pins.append(pending if last is None else p - last - 1)
            elems.append(("slot", "term", t))
            last = p
        if last is not None:
            pending = 0
        run.clear()

    while i < len(text):
        if text[i].isspace():
            i += 1
        elif text[i] == "[":
            flush()
            j, opened = i + 1, 1
            while opened:
                opened += {"[": 1, "]": -1}.get(text[j], 0)
                j += 1
            items = Parser(lex("[" + text[i + 1 : j - 1] + "]")).base()[2]
            slot = _join([lower_span(x, an, gaps) for x in items], "or")
            if slot is not None:
                elems.append(slot)
                pins.append(pending)
                pending = 0
            i = j
        else:
            j = i
            while j < len(text) and not text[j].isspace() and text[j] != "[":
                j += 1
            w = text[i:j]
            if set(w) == {"_"}:
                flush()
                pending += len(w)
            else:
                run.append(w)
            i = j
    flush()
    if not elems:
        return None
    if len(elems) == 1:
        return elems[0]
    pins = pins[1:]
    if slop >= 0:
        floor = sum(pins)
        return ("gaps", floor, min(floor + slop, U32), ("ordered", elems))
    x = elems[0]
    for g, e in zip(pins, elems[1:]):
        x = ("gaps", g, g, ("ordered", [x, e]))
    return x


def _min(pct: bool, n: int, items: int) -> int:
    """The kids an AT LEAST needs: n, or ceil(n% of the items)."""
    return -(-n * items // 100) if pct else n


def tokenless(node, an) -> bool:
    """Whether a written item analyzes to no token at all (stopwords, filtered words): such an AT
    LEAST item drops out before counting, as in every list (query-shape lead decision 2)."""
    k = node[0]
    if k == "word":
        return node[2] is None and "*" not in node[1] and "?" not in node[1] and an.kept(node[1].lower()) is None
    if k == "phrase":
        return all(an.kept(w) is None for w in re.sub(r"\[[^\]]*\]", " ", node[1]).split() if set(w) != {"_"}) and "[" not in node[1]
    if k in ("or", "and"):
        return all(tokenless(x, an) for x in node[1])
    if k == "list":
        return all(tokenless(x, an) for x in node[2])
    if k == "atleast":
        return all(tokenless(x, an) for x in node[3])
    if k == "andnot":
        return tokenless(node[1], an) and all(tokenless(x, an) for x in node[2])
    if k in ("boost", "constant", "within", "in"):
        return tokenless(node[2], an)
    if k == "prox":
        return tokenless(node[3], an) and tokenless(node[4], an)
    if k == "rel":
        return tokenless(node[2], an) and tokenless(node[3], an)
    return False  # *, MATCHES, ranges


def _counted(items, low, nothing, an):
    """(kids, len): each item lowered; one that dropped out, or analyzes to no token, leaves
    before counting; one with tokens that lowers to nothing counts, then leaves the kids."""
    kids, n = [], 0
    for x in items:
        q = low(x)
        if q is None:
            continue
        if q == nothing:
            n += not tokenless(x, an)
            continue
        kids.append(q)
        n += 1
    return kids, n


def lower_span(node, an, gaps, rel_left=False):
    """A span; None where it dropped out (stopwords alone), as the engine's `Lower::span`."""
    k = node[0]
    sp = lambda x: lower_span(x, an, gaps)
    if k == "boost":
        s = lower_span(node[2], an, gaps, rel_left)
        return None if s is None else ("sboost", node[1], s)
    if k == "constant":
        raise TinqlError("tinql-constant-not-whole-query")
    if k == "atleast":
        _, pct, n, items = node
        kids, length = _counted(items, sp, ("or", []), an)
        if length == 0:
            return None
        m = _min(pct, n, length)
        if m == 0 or m > len(kids):
            return ("or", [])
        if m == 1:
            return _join(kids, "or")
        if m == len(kids):
            return _join(kids, "unordered")
        combos = list(combinations(range(len(kids)), m))
        if len(combos) > 64:
            raise TinqlError("tinql-at-least-too-wide")
        # copies match as their items do; each written item weighs once (`satleast` keeps them)
        return ("satleast", kids, ("or", [("unordered", [kids[i] for i in c]) for c in combos]))
    if k == "word":
        return _slot_of_word(node, an)
    if k == "matches":
        return ("slot", "regex", node[1])
    if k == "range":
        return ("slot", "range", (node[1], node[2]))
    if k == "star":
        if rel_left:
            return ("whole",)
        raise TinqlError("tinql-match-all-in-span")
    if k == "phrase":
        s = _phrase(node[1], node[2], an, gaps)
        return ("or", []) if s is None else s
    if k in ("or", "list") and not (k == "list" and node[1]):
        return _join([sp(x) for x in node[-1]], "or")
    if k in ("and", "list"):
        return _join([sp(x) for x in node[-1]], "unordered")
    if k == "andnot":
        s = sp(node[1])
        s = ("or", []) if s is None else s  # nothing positive left to exclude from
        for n in node[2]:
            if (n := sp(n)) is not None:
                s = ("rel", "not ENCLOSES", s, n)
        return s
    if k == "prox":
        _, then, n, a, b = node
        a, b = sp(a), sp(b)
        if a is None or b is None:
            return b if a is None else a
        return ("gaps", 0, n, ("ordered" if then else "unordered", [a, b]))
    if k in ("within", "in"):
        s = sp(node[2])
        return None if s is None else ("maxwidth" if k == "within" else "window", node[1], s)
    if k == "rel":
        a, b = lower_span(node[2], an, gaps, rel_left=True), sp(node[3])
        # a side that dropped out: a positive relation keeps the other side, as an AND; a negated
        # one with no left side has nothing to exclude from
        if a is None:
            return (None if b is None else ("or", [])) if node[1].startswith("not ") else b
        return a if b is None else ("rel", node[1], a, b)
    raise ValueError(node)


def lower(node, an, gaps):
    """A boolean; None where it dropped out (stopwords alone), as the engine's `Lower::boolean`."""
    k = node[0]
    if k == "boost":
        q = lower(node[2], an, gaps)
        return None if q is None else ("boost", node[1], q)
    if k == "constant":
        raise TinqlError("tinql-constant-not-whole-query")
    if k == "atleast":
        _, pct, n, items = node
        kids, length = _counted(items, lambda x: lower(x, an, gaps), ("or", []), an)
        if length == 0:
            return None
        m = _min(pct, n, length)
        if m == 0 or m > len(kids):
            return ("atleast", m, kids)
        if m == 1:
            return _join(kids, "or")
        if m == len(kids):
            return _join(kids, "and")
        return ("atleast", m, kids)
    if k == "word":
        return _slot_of_word(node, an)
    if k in ("matches", "range"):
        return lower_span(node, an, gaps)
    if k == "star":
        return ("any",)
    if k in ("or", "list") and not (k == "list" and node[1]):
        return _join([lower(x, an, gaps) for x in node[-1]], "or")
    if k in ("and", "list"):
        return _join([lower(x, an, gaps) for x in node[-1]], "and")
    if k == "andnot":
        pos, negs = lower(node[1], an, gaps), [n for x in node[2] if (n := lower(x, an, gaps)) is not None]
        if pos is None:
            return ("or", []) if negs else None
        return ("andnot", pos, negs) if negs else pos
    if k == "phrase":
        s = _phrase(node[1], node[2], an, gaps)
        return ("or", []) if s is None else ("span", s)
    s = lower_span(node, an, gaps)
    return None if s is None else ("span", s)


def compile_query(text: str, an: Analysis = PLAIN, gaps: str = "collapse"):
    """The leaf for `text` on a field with analysis `an` and position gaps `gaps`; a query that
    drops out entirely (stopwords alone) matches nothing."""
    return compile_leaf(text, an, gaps)[0]


def compile_leaf(text: str, an: Analysis = PLAIN, gaps: str = "collapse"):
    """(the leaf's query, its constant score or None): `(q)^=c` around the whole text scores c."""
    node, constant = parse(text), None
    if node[0] == "constant":
        constant, node = node[1], node[2]
    q = lower(node, an, gaps)
    return ("or", []) if q is None else q, constant


# ---- spans by brute force ----


def window(f, n: int):
    """The positional filter's inclusive window for a row of `n` terms, or None."""
    kind, a = f[0], f[1]
    pct = lambda p: -(-min(n * min(p, 100), U32) // 100)  # ceil(sat(len*min(p,100))/100)
    if kind == "first_words":
        return None if a == 0 else (0, a - 1)
    if kind == "first_pct":
        c = pct(a)
        return None if c == 0 else (0, c - 1)
    if kind == "last_words":
        return None if n == 0 or a == 0 else (n - min(a, n), n - 1)
    if kind == "last_pct":
        c = pct(a)
        return None if c == 0 else (n - c, n - 1)
    if kind == "middle_pct":
        x = -(-(n * (100 - min(a, 100))) // 200)
        return None if n - x - 1 < x else (x, n - x - 1)
    if kind == "words":
        b = f[2]
        return None if a > b or b == 0 else (max(a, 1) - 1, b - 1)
    raise ValueError(f)


def minimal(ws):
    """The minimal intervals of witnesses (s, e, g): none strictly contains another; among equal
    intervals the smallest gap count."""
    best = {}
    for s, e, g in ws:
        if (s, e) not in best or g < best[(s, e)]:
            best[(s, e)] = g
    return sorted((s, e, g) for (s, e), g in best.items() if not any((s2, e2) != (s, e) and s <= s2 and e2 <= e for (s2, e2) in best))


@dataclass
class Row:
    pos: dict  # term -> sorted positions
    n: int  # terms (the BM25 length)
    extent: int


def row_of(value, gaps: str, an: Analysis = PLAIN) -> Row | None:
    """A field value's terms and positions, placed as the index places them: whitespace tokens,
    analyzed by `an`; array elements follow on under collapse and stand 100 positions apart under
    preserve."""
    if value is None:
        return None
    # NULL elements are dropped before placing, as the extension drops them
    elements = [e for e in value if e is not None] if isinstance(value, list) else [value]
    pos, placed = {}, place(elements, gaps, an)
    for t, p in placed:
        pos.setdefault(t, []).append(p)
    last = placed[-1][1] if placed else -1
    return Row(pos, len(placed), max(len(placed), last + 1))


def bare(s):
    """`s` without its boosts (a boost never changes where a span matches)."""
    if not isinstance(s, tuple):
        return s
    if s[0] == "sboost":
        return bare(s[2])
    if s[0] == "satleast":
        return bare(s[2])
    return tuple([bare(x) if isinstance(x, tuple) else [bare(y) for y in x] if isinstance(x, list) else x for x in s])


def antichain(s, row: Row, swaps: bool, gap_read=False):
    k = s[0]
    if k in ("sboost", "satleast"):
        return antichain(s[2], row, swaps, gap_read)
    if k == "slot":
        test = term_test(s[1], s[2], swaps)
        return minimal((p, p, 0) for t, ps in row.pos.items() if test(t) for p in ps)
    if k == "whole":
        return [(0, row.extent - 1, 0)] if row.n > 0 else []
    if k == "or":
        return minimal(w for c in s[1] for w in antichain(c, row, swaps, gap_read))
    if k == "ordered":
        return ordered([antichain(c, row, swaps) for c in s[1]])
    if k == "unordered":
        if gap_read:
            orders = {repr(o): o for o in permutations(s[1])}.values()  # distinct orders
            return minimal(w for o in orders for w in ordered([antichain(c, row, swaps) for c in o]))
        kids = [antichain(c, row, swaps) for c in s[1]]
        ws = []
        for choice in product(*kids):
            if any(bare(s[1][a]) == bare(s[1][b]) and choice[a][:2] == choice[b][:2] for a in range(len(choice)) for b in range(a)):
                continue  # structurally equal children choose distinct intervals
            ws.append((min(c[0] for c in choice), max(c[1] for c in choice), 0))
        return minimal(ws)
    if k == "gaps":
        _, lo, hi, inner = s
        return [w for w in antichain(inner, row, swaps, gap_read=True) if lo <= w[2] <= hi]
    if k == "maxwidth":
        return [(a, b, 0) for a, b, _ in antichain(s[2], row, swaps) if b - a + 1 <= s[1]]
    if k == "window":
        w = window(s[1], row.n)
        return [] if w is None else [(a, b, 0) for a, b, _ in antichain(s[2], row, swaps) if w[0] <= a and b <= w[1]]
    if k == "rel":
        op, A, B = s[1], antichain(s[2], row, swaps), antichain(s[3], row, swaps)
        neg = op.startswith("not ")
        test = {
            "ENCLOSES": lambda a, b: a[0] <= b[0] and b[1] <= a[1],
            "ENCLOSED": lambda a, b: b[0] <= a[0] and a[1] <= b[1],
            "OVERLAPPING": lambda a, b: a[0] <= b[1] and b[0] <= a[1],
            "BEFORE": lambda a, b: b[0] > a[0],
            "AFTER": lambda a, b: b[0] < a[0],
        }[op.removeprefix("not ")]
        return [(a[0], a[1], 0) for a in A if any(test(a, b) for b in B) != neg]
    raise ValueError(s)


def ordered(kids):
    """Ordered's minimal intervals, each with the gap count of the chain the spec reports for it."""
    if any(not k for k in kids):
        return []
    ws = []

    def walk(i, start, end):
        if i == len(kids):
            ws.append((start, end, 0))
            return
        for s, e, _ in kids[i]:
            if i == 0 or s > end:
                walk(i + 1, s if i == 0 else start, e)

    walk(0, None, None)
    out = []
    for s1, en, _ in minimal(ws):
        chain = [max((w for w in kids[-1] if w[1] == en), key=lambda w: w[0])]
        for k in reversed(kids[:-1]):
            chain.insert(0, max((w for w in k if w[1] < chain[0][0]), key=lambda w: w[0]))
        assert chain[0][0] == s1, (chain, s1)
        out.append((s1, en, (en - s1 + 1) - sum(e - s + 1 for s, e, _ in chain)))
    return out


# ---- a leaf ----


def matches(q, row: Row, swaps: bool) -> bool:
    k = q[0]
    if k == "slot":
        test = term_test(q[1], q[2], swaps)
        return any(test(t) for t in row.pos)
    if k == "any":
        return row.n > 0
    if k == "boost":
        return matches(q[2], row, swaps)
    if k == "atleast":
        hits = sum(matches(c, row, swaps) for c in q[2])  # every kid, as the engine counts
        return row.n > 0 if q[1] == 0 else hits >= q[1]
    if k == "and":
        return all(matches(c, row, swaps) for c in q[1])
    if k == "or":
        return any(matches(c, row, swaps) for c in q[1])
    if k == "andnot":
        return matches(q[1], row, swaps) and not any(matches(c, row, swaps) for c in q[2])
    if k == "span":
        return bool(antichain(q[1], row, swaps))
    raise ValueError(q)


def scoring_weights(q) -> dict:
    """TIN's additive rule (query-shape spec, "Weights"): each positive scoring term's weight, the
    sum over its occurrences of the product of the boosts above each: plain terms and phrase
    words, a fuzzy term's literal; never patterns, ranges, MATCHES or *, nor the excluded side of
    AND NOT and the NOT relations. A boolean AT LEAST weighs every kid; one in a span each written
    item once."""
    out = {}

    def walk(x, w):
        k = x[0]
        if k == "slot":
            if x[1] == "term":
                out[x[2]] = out.get(x[2], 0.0) + w
            elif x[1] == "fuzzy":
                out[x[2][0]] = out.get(x[2][0], 0.0) + w
        elif k in ("boost", "sboost"):
            walk(x[2], w * x[1])
        elif k == "atleast":
            for c in x[2]:
                walk(c, w)
        elif k == "satleast":
            for c in x[1]:
                walk(c, w)
        elif k in ("and", "or", "ordered", "unordered"):
            for c in x[1]:
                walk(c, w)
        elif k == "andnot":
            walk(x[1], w)
        elif k == "span":
            walk(x[1], w)
        elif k == "gaps":
            walk(x[3], w)
        elif k in ("maxwidth", "window"):
            walk(x[2], w)
        elif k == "rel":
            walk(x[2], w)
            if not x[1].startswith("not "):
                walk(x[3], w)

    walk(q, 1.0)
    return out


def scoring_terms(q) -> Counter:
    """The leaf's positive scoring terms with their written counts (foundation revision 5: a term
    written n times weighs n): plain terms and phrase words, a fuzzy term's literal; never
    patterns, ranges, MATCHES or *, nor the excluded side of AND NOT and the NOT relations."""
    out = Counter()

    def walk(x):
        k = x[0]
        if k == "slot":
            if x[1] == "term":
                out[x[2]] += 1
            elif x[1] == "fuzzy":
                out[x[2][0]] += 1
        elif k in ("and", "or", "ordered", "unordered"):
            for c in x[1]:
                walk(c)
        elif k == "andnot":
            walk(x[1])
        elif k == "span":
            walk(x[1])
        elif k == "gaps":
            walk(x[3])
        elif k in ("maxwidth", "window"):
            walk(x[2])
        elif k == "rel":
            walk(x[2])
            if not x[1].startswith("not "):
                walk(x[3])

    walk(q)
    return out
