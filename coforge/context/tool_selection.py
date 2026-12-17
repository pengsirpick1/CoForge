"""Exact lookup, server filtering and lexical BM25 for deferred MCP tools."""
from collections import Counter
from functools import cached_property
from math import log1p
import re


ALIASES = {
    "pr": "pull request", "合并请求": "pull request", "拉取请求": "pull request",
    "分支": "branch", "提交": "commit", "差异": "diff", "状态": "status",
    "问题": "issue", "仓库": "repository", "文件": "file", "历史": "log",
    "变更": "diff", "列表": "list", "暂存": "staged", "合并": "merge",
}


def tokens(text):
    words = re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", text.lower())
    for key, expansion in ALIASES.items():
        if key in words or (not key.isascii() and key in text):
            words.extend(expansion.split())
    return [w.removesuffix("s") if w.endswith("s") and not w.endswith(("us", "ss"))
            else w for w in words]


def brief(description):
    line = " ".join(description.split())
    sentence = re.split(r"(?<=[.!?。！？])\s+|(?<=。)", line, maxsplit=1)[0]
    return sentence if len(sentence) <= 96 else sentence[:95] + "…"


class ToolIndex:
    def __init__(self, entries):
        self.entries = dict(entries)

    @cached_property
    def corpus(self):
        docs = {name: Counter(tokens(name) * 3 + tokens(description))
                for name, description in self.entries.items()}
        df = Counter(word for doc in docs.values() for word in doc)
        avg = sum(doc.total() for doc in docs.values()) / len(docs)
        return docs, df, avg

    def search(self, query, max_results=5):
        if not isinstance(query, str) or not query.strip():
            raise ValueError("Expected a nonempty query")
        if type(max_results) is not int or not 1 <= max_results <= 10:
            raise ValueError("max_results must be 1..10")
        query = query.strip()
        if query in self.entries:
            return [query]
        if query.lower().startswith("select:"):
            names = (q.strip() for q in query.partition(":")[-1].split(","))
            return list(dict.fromkeys(n for n in names if n in self.entries))[:max_results]

        candidates = list(self.entries)
        first, _, rest = query.partition(" ")
        server = first.lower().removeprefix("mcp__").removesuffix("__")
        prefix = f"mcp__{server}__"
        matches = [n for n in candidates if n.lower().startswith(prefix)]
        if matches or first.lower().startswith("mcp__"):
            candidates = matches
            query = rest.strip()
        if not query or not candidates:
            return candidates[:max_results]

        docs, df, avg = self.corpus
        terms = set(tokens(query))
        scores = {}
        for name in candidates:
            doc = docs[name]
            norm = 1.2 * (0.25 + 0.75 * doc.total() / avg)
            score = sum(log1p((len(docs) - df[t] + 0.5) / (df[t] + 0.5))
                        * doc[t] * 2.2 / (doc[t] + norm) for t in terms if doc[t])
            if score > 0:
                scores[name] = score
        return sorted(scores, key=lambda n: (-scores[n], n))[:max_results]
