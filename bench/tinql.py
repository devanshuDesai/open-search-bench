"""TINQL for the SQL oracle, written from pg_bitbm25's query-language spec
(docs/superpowers/specs/2026-12-03-query-language-design.md, revision 9: "Syntax", "Semantics",
the span table and the positional-filter formulas), sharing no code with the engine.

The analysis is the oracle tables' (`tokenizer = 'whitespace'`, case and accent folding on
lowercase ASCII words): a word is its lowercased self. Escapes are not read (NotImplementedError).
Spans are evaluated by brute force: every witness per the table, then the minimal ones.
"""

import re
from collections import Counter
from dataclasses import dataclass
from itertools import permutations, product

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


def _num(s: str) -> int:
    if not s.isdigit():
        raise TinqlError(f"expected a number, found {s!r}")
    v = int(s)
    if v > U32:
        raise TinqlError("tinql-number-out-of-range")
    return v


def lex(text: str) -> list[Tok]:
    toks, i, depth = [], 0, []
    while i < len(text):
        c = text[i]
        if c.isspace():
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
        return p is not None and (p.kind in ("(", "[", "phrase", "word") or (p.kind == "kw" and p.text in ("ALL", "MATCHES", "CONTAINS")))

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
        x = self.base()
        if self.kw("WITHIN"):
            self.take()
            x = ("within", _num(self.take().text), x)
        return x

    def base(self):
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


def _slot_of_word(node):
    _, text, fuzzy = node
    t = text.lower()
    if fuzzy is not None:
        return ("slot", "fuzzy", (t, fuzzy[0], fuzzy[1]))
    if "*" in t or "?" in t:
        return ("slot", "wild", t)
    return ("slot", "term", t)


def _phrase(text, slop, swaps):
    """Elements and pinned gaps from the phrase text, then the spec's lowering."""
    elems, gaps, pending, i = [], [], 0, 0
    while i < len(text):
        if text[i].isspace():
            i += 1
        elif text[i] == "[":
            j, opened = i + 1, 1
            while opened:
                opened += {"[": 1, "]": -1}.get(text[j], 0)
                j += 1
            items = Parser(lex("[" + text[i + 1 : j - 1] + "]")).base()[2]
            elems.append(("or", [lower_span(x) for x in items]))
            gaps.append(pending)
            pending, i = 0, j
        else:
            j = i
            while j < len(text) and not text[j].isspace() and text[j] != "[":
                j += 1
            w = text[i:j]
            if set(w) == {"_"}:
                pending += len(w)
            else:
                elems.append(("slot", "term", w.lower()))
                gaps.append(pending)
                pending = 0
            i = j
    if not elems:
        return None
    if len(elems) == 1:
        return elems[0]
    gaps = gaps[1:]
    if slop >= 0:
        floor = sum(gaps)
        return ("gaps", floor, min(floor + slop, U32), ("ordered", elems))
    x = elems[0]
    for g, e in zip(gaps, elems[1:]):
        x = ("gaps", g, g, ("ordered", [x, e]))
    return x


def lower_span(node, rel_left=False):
    k = node[0]
    if k == "word":
        return _slot_of_word(node)
    if k == "matches":
        return ("slot", "regex", node[1])
    if k == "range":
        return ("slot", "range", (node[1], node[2]))
    if k == "star":
        if rel_left:
            return ("whole",)
        raise TinqlError("tinql-match-all-in-span")
    if k == "phrase":
        s = _phrase(node[1], node[2], False)
        if s is None:
            raise NotImplementedError("an empty phrase in a span")
        return s
    if k in ("or", "list") and not (k == "list" and node[1]):
        return ("or", [lower_span(x) for x in node[-1]])
    if k in ("and", "list"):
        return ("unordered", [lower_span(x) for x in node[-1]])
    if k == "andnot":
        s = lower_span(node[1])
        for n in node[2]:
            s = ("rel", "not ENCLOSES", s, lower_span(n))
        return s
    if k == "prox":
        _, then, n, a, b = node
        return ("gaps", 0, n, ("ordered" if then else "unordered", [lower_span(a), lower_span(b)]))
    if k == "within":
        return ("maxwidth", node[1], lower_span(node[2]))
    if k == "in":
        return ("window", node[1], lower_span(node[2]))
    if k == "rel":
        return ("rel", node[1], lower_span(node[2], rel_left=True), lower_span(node[3]))
    raise ValueError(node)


def lower(node):
    k = node[0]
    if k == "word":
        return _slot_of_word(node)
    if k in ("matches", "range"):
        return lower_span(node)
    if k == "star":
        return ("any",)
    if k in ("or", "list") and not (k == "list" and node[1]):
        return ("or", [lower(x) for x in node[-1]])
    if k in ("and", "list"):
        return ("and", [lower(x) for x in node[-1]])
    if k == "andnot":
        return ("andnot", lower(node[1]), [lower(x) for x in node[2]])
    if k == "phrase":
        s = _phrase(node[1], node[2], False)
        return ("or", []) if s is None else ("span", s)
    return ("span", lower_span(node))


def compile_query(text: str):
    return lower(parse(text))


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


def row_of(value, gaps: str) -> Row | None:
    """A field value's terms and positions, placed as the index places them: whitespace tokens,
    folded; array elements follow on under collapse and stand 100 positions apart under preserve."""
    if value is None:
        return None
    # NULL elements are dropped before placing, as the extension drops them
    elements = [e for e in value if e is not None] if isinstance(value, list) else [value]
    pos, last, n = {}, -1, 0
    for k, e in enumerate(elements):
        for j, t in enumerate(e.lower().split()):
            last += 100 if gaps == "preserve" and j == 0 and k > 0 else 1
            pos.setdefault(t, []).append(last)
            n += 1
    return Row(pos, n, max(n, last + 1))


def antichain(s, row: Row, swaps: bool, gap_read=False):
    k = s[0]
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
            if any(s[1][a] == s[1][b] and choice[a][:2] == choice[b][:2] for a in range(len(choice)) for b in range(a)):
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
    if k == "and":
        return all(matches(c, row, swaps) for c in q[1])
    if k == "or":
        return any(matches(c, row, swaps) for c in q[1])
    if k == "andnot":
        return matches(q[1], row, swaps) and not any(matches(c, row, swaps) for c in q[2])
    if k == "span":
        return bool(antichain(q[1], row, swaps))
    raise ValueError(q)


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
