"""本地检索已激活的 Skill，任务文本和索引均不另行持久化。"""
from collections import Counter
import json
import re

from .budget import Breakdown

MAX_SKILLS = 3
MAX_TOKENS = 1536
STOP = {"the", "and", "for", "with", "this", "that", "use", "from", "please", "skill",
        "请帮", "帮我", "一下", "这个", "进行", "需要", "使用"}


def terms(text):
    text = text.casefold()
    words = set(re.findall(r"[a-z][a-z0-9]{1,}", text))
    words.update(re.findall(r"(?=([一-鿿]{2}))", text))
    return words - STOP


def title_terms(title):
    # 不用中文标题内部任意二字触发，避免“流程核查”跨词命中“线程核查”的“程核”。
    if not isinstance(title, str):
        return set()
    result = set()
    for word in re.findall(r"[a-zA-Z][a-zA-Z0-9]+|[一-鿿]{2,}", title):
        if word.isascii():
            result.update(terms(word))
        else:
            result.update((word[:2], word[-2:]))
    return result - STOP


def descriptor(text):
    try:
        value = json.loads(text)
    except ValueError:
        return terms(text), set()
    if isinstance(value, dict) and isinstance(value.get("when"), list):
        triggers = " ".join(part for part in value["when"] if isinstance(part, str))
        title = value.get("title")
        return terms(triggers), title_terms(title)
    return terms(text), set()


def references(selected):
    if not selected:
        return []
    content = json.dumps({"skill_reference_only": selected}, sort_keys=True, ensure_ascii=False)
    return [{"role": "assistant", "content": content}]


def select(catalog, query, available):
    # 显式点名时仅选指定键，未知键不能激活旧版或待审候选。
    named = set(re.findall(r"(?<![\w.])skill\.[a-z][a-z0-9_]{0,42}\b", query.lower(), re.ASCII))
    wanted = terms(query)
    ranked = []
    fields = {key: descriptor(text) for key, text in catalog.items()}
    # 多个标题中的通用词（如“核查”）只能辅助排序，不能独自触发加载。
    frequency = Counter(token for _, title in fields.values() for token in title)
    for key, (triggers, title) in fields.items():
        name = key.removeprefix("rsi.")
        if named:
            if name in named:
                ranked.append((0, key))
            continue
        tags = terms(name.removeprefix("skill."))
        hit = wanted & triggers
        titles = wanted & title
        keys = wanted & tags
        if hit or keys or any(frequency[token] == 1 for token in titles):
            score = 4 * len(hit) + 2 * len(keys) + len(titles)
            ranked.append((-score, key))
    chosen = {}
    budget = min(MAX_TOKENS, available // 12)
    for _, key in sorted(ranked):
        trial = {**chosen, key: catalog[key]}
        if Breakdown.measure(references(trial), []).total <= budget:
            chosen = trial
        if len(chosen) == MAX_SKILLS:
            break
    return chosen
