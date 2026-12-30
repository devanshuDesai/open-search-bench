"""Rows for the write-path gates' single-row, static-list and policy runs (bitbm25 write-path plan,
Task 5): deterministic text in the language each shipped analyzer is for (English, source code,
Chinese, Japanese, Korean), from one seeded generator per call, so both sides of a pair insert the
same rows in the same order.

Words are drawn Zipf-like from small embedded vocabularies, with a numbered tail (`word17`, `数据3`)
so a row's terms keep varying: repeated text would compress to a few terms in an analyzed record and
understate what a row costs (the plan's fixture audit).
"""

import random

CORPORA = ("english", "code", "zh", "ja", "ko")

_EN = ["the", "of", "and", "to", "in", "is", "that", "for", "it", "as", "was", "with", "be", "by", "on", "not", "he", "this", "are", "or", "his", "from", "at", "which", "but", "have", "an", "they", "you", "were", "her", "she", "there", "been", "one", "all", "we", "their", "has", "would", "when", "if", "so", "no", "what", "up", "out", "who", "them", "some", "could", "more", "into", "time", "only", "other", "new", "then", "about", "any", "these", "may", "first", "must", "people", "way", "over", "such", "even", "most", "made", "after", "also", "did", "many", "before", "should", "well", "through", "work", "just", "where", "years", "much", "state", "long", "great", "both", "because", "system", "index", "search", "query", "table", "value", "number", "between", "those", "each", "under", "never", "same", "while", "last", "life", "found", "might", "point", "world", "part", "right", "three", "small", "large", "every", "again", "place", "still", "group", "order", "since", "without", "public", "court", "high", "data", "case", "read", "write", "fast", "slow", "merge", "segment", "pending", "insert", "update", "record", "result", "score", "rank", "field", "token", "term", "vacuum", "during", "build", "page", "lock", "wait", "flush", "memory", "disk", "file", "cache", "reader", "writer", "backend", "server", "client", "stream", "replica", "standby", "window", "budget", "limit", "count", "rows", "bytes", "level", "second", "minute", "hour", "daily", "report", "review", "change", "design", "gate", "measure"]

_CODE_PARTS = ["get", "set", "user", "name", "id", "cache", "fetch", "store", "load", "save", "parse", "render", "index", "query", "row", "column", "table", "node", "tree", "list", "map", "key", "value", "item", "buffer", "reader", "writer", "stream", "token", "term", "score", "page", "block", "chain", "segment", "merge", "flush", "lock", "guard", "state", "config", "option", "error", "result", "count", "size", "len", "max", "min", "next", "prev", "head", "tail", "open", "close", "begin", "commit"]

_ZH = ["数据", "索引", "查询", "搜索", "系统", "用户", "文件", "服务", "网络", "时间", "问题", "方法", "结果", "信息", "程序", "管理", "设计", "开发", "测试", "性能", "内存", "磁盘", "缓存", "记录", "更新", "插入", "删除", "合并", "分析", "文本", "中文", "处理", "速度", "版本", "功能", "模块", "接口", "安全", "配置", "日志", "错误", "读取", "写入", "事务", "并发", "锁定", "等待", "提交", "回滚", "北京", "上海", "学校", "老师", "学生", "公司", "市场", "经济", "社会", "历史", "文化", "科学", "技术", "自然", "世界", "国家", "城市", "生活", "工作", "朋友", "家庭"]

_JA = ["データ", "検索", "索引", "システム", "ユーザー", "ファイル", "サーバー", "ネットワーク", "時間", "問題", "方法", "結果", "情報", "プログラム", "管理", "設計", "開発", "試験", "性能", "メモリ", "ディスク", "キャッシュ", "記録", "更新", "挿入", "削除", "分析", "文章", "処理", "速度", "機能", "東京", "大阪", "学校", "先生", "学生", "会社", "市場", "経済", "社会", "歴史", "文化", "科学", "技術", "自然", "世界", "国家", "都市", "生活", "仕事", "友達", "家族", "です", "ます", "した", "する", "ありません", "ください", "これ", "それ", "あれ", "とても", "すこし", "ひらがな", "カタカナ"]

_JA_JOIN = ["は", "が", "を", "に", "で", "と", "の", "も"]

_KO = ["데이터", "검색", "색인", "시스템", "사용자", "파일", "서버", "네트워크", "시간", "문제", "방법", "결과", "정보", "프로그램", "관리", "설계", "개발", "시험", "성능", "메모리", "디스크", "캐시", "기록", "갱신", "삽입", "삭제", "분석", "문장", "처리", "속도", "기능", "서울", "부산", "학교", "선생님", "학생", "회사", "시장", "경제", "사회", "역사", "문화", "과학", "기술", "자연", "세계", "국가", "도시", "생활", "일", "친구", "가족", "합니다", "했습니다", "있습니다", "없습니다", "그리고", "하지만", "매우", "조금"]


def _zipf(rng: random.Random, words: list[str]) -> str:
    """A word by Zipf-like rank (rank r with weight 1 / (r + 1)), sometimes numbered."""
    w = words[min(int(len(words) * rng.random() ** 2.5), len(words) - 1)]
    return w + str(rng.randrange(1000)) if rng.random() < 0.15 else w


def _english(rng: random.Random, words: int) -> str:
    return " ".join(_zipf(rng, _EN) for _ in range(words))


def _ident(rng: random.Random) -> str:
    parts = [rng.choice(_CODE_PARTS) for _ in range(rng.randint(1, 3))]
    if rng.random() < 0.5:
        return parts[0] + "".join(p.capitalize() for p in parts[1:])
    return "_".join(parts)


def _code(rng: random.Random, words: int) -> str:
    out, n = [], 0
    while n < words:
        f, a, b = _ident(rng), _ident(rng), _ident(rng)
        out.append(rng.choice([f"def {f}({a}, {b}):", f"{a} = self.{f}({b})", f"return {a}.{f}({b}[{rng.randrange(64)}])",
                               f"if {a} is None: raise {f.capitalize()}Error('{b}')", f"for {a} in {b}: {f}({a})"]))
        n += 4
    return " ".join(out)


def _zh(rng: random.Random, words: int) -> str:
    return "".join(_zipf(rng, _ZH) + ("，" if rng.random() < 0.1 else "") for _ in range(words)) + "。"


def _ja(rng: random.Random, words: int) -> str:
    return "".join(_zipf(rng, _JA) + rng.choice(_JA_JOIN) for _ in range(words)) + "。"


def _ko(rng: random.Random, words: int) -> str:
    return " ".join(_zipf(rng, _KO) for _ in range(words)) + "."


_GEN = {"english": _english, "code": _code, "zh": _zh, "ja": _ja, "ko": _ko}


def rows(corpus: str, n: int, seed: int = 0, words: int = 40) -> list[str]:
    """`n` rows of about `words` words in `corpus`, the same for the same seed."""
    rng = random.Random(f"{corpus}:{seed}")
    gen = _GEN[corpus]
    return [gen(rng, rng.randint(words // 2, words * 3 // 2)) for _ in range(n)]


def static_rows(total_bytes: int, seed: int = 0) -> list[str]:
    """English rows from one seeded generator until they hold `total_bytes` of raw text (the static
    list, I23: the same rows in the same order on both sides)."""
    rng, out, n = random.Random(f"static:{seed}"), [], 0
    while n < total_bytes:
        r = _english(rng, rng.randint(20, 60))
        out.append(r)
        n += len(r.encode())
    return out


ROW_TRIGGER = 16_384  # W0's row trigger for a flush (pg/src/pending.rs FLUSH_ROWS)


def policy_rows(threshold_bytes: int, seed: int = 0) -> list[str]:
    """Rows of at least threshold / 14,000 bytes each, enough to reach 0.9 x the threshold, so the
    list reaches it before W0's 16,384-row trigger (R27's threshold-policy list)."""
    size = -(-threshold_bytes // 14_000)
    rng, out, n = random.Random(f"policy:{seed}"), [], 0
    while n < 0.9 * threshold_bytes:
        r = _english(rng, 8)
        while len(r.encode()) < size:
            r += " " + _zipf(rng, _EN)
        out.append(r)
        n += len(r.encode())
    assert len(out) < ROW_TRIGGER
    return out
