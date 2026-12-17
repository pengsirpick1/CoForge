"""A single atomically replaced journal per scope. Never trust client verdicts."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
from uuid import uuid4

from ..evaluation.collector import now
from ..harness import digest
from ..memory.store import SECRET
from ..team.server import load, save

SCOPES = ("global", "project", "user")
LIMITS = {"runtime.parallel_reads": (1, 8), "runtime.memory_tokens": (256, 4000)}


def check(key, value):
    if not isinstance(key, str) or not re.fullmatch(r"(prompt|skill|memory|runtime)\.[a-z][a-z0-9_]{0,42}", key):
        raise ValueError("无效的策略类型或名称")
    if key.startswith("runtime.") and key not in LIMITS:
        raise ValueError("未授权的运行参数")
    if value is None:
        return
    if key in LIMITS:
        lo, hi = LIMITS[key]
        if type(value) is not int or not lo <= value <= hi:
            raise ValueError("参数超出允许范围")
    elif not isinstance(value, str) or not value.strip() or len(value) > 1000 or SECRET.search(value):
        raise ValueError("策略为空、过长或疑似凭据")


def validate_patch(p):
    if not isinstance(p, dict) or set(p) != {"scope", "key", "value", "cause", "reason"} or p["scope"] not in SCOPES:
        raise ValueError("候选字段不合法")
    check(p["key"], p["value"])
    for text in (p["reason"], p["cause"]):
        if not isinstance(text, str) or not text.strip() or len(text) > 500 or SECRET.search(text):
            raise ValueError("归因或理由不合法")


def updated(policies, patch):
    validate_patch(patch)
    result = policies.copy()
    key, value = patch["key"], patch["value"]
    if result.get(key) == value:
        raise ValueError("策略没有变化")
    if value is None:
        del result[key]
    else:
        result[key] = value
    if len(json.dumps(result, ensure_ascii=False)) > 6000:
        raise ValueError("单层策略超出预算")
    return result


@contextmanager
def locked(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.with_suffix(".lock").open("a+b") as f:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield  # Closing releases the OS lock even after exceptions or process failure.


class Journal:
    def __init__(self, path, scope):
        self.path = Path(path)
        self.scope = scope

    def read(self):
        return load(self.path, {"versions": [{"version": 1, "policies": {}}], "items": {}})

    def head(self):
        v = self.read()["versions"][-1]
        return dict(version=v["version"], policies=v["policies"])

    def propose(self, patch, version, author, evidence, draft=None):
        with locked(self.path):
            data = self.read()
            base = data["versions"][-1]
            if draft:
                for prior in data["items"].values():
                    if prior.get("draft") == draft and prior["author"] == author:
                        if prior["patch"] != patch or prior["base"] != version:
                            raise ValueError("重复提交内容不一致")
                        return prior
            if type(version) is not int or version != base["version"] or patch["scope"] != self.scope:
                raise ValueError("候选基线已变更或范围不匹配")
            updated(base["policies"], patch)
            item = dict(id=uuid4().hex, draft=draft, author=author, patch=patch, base=version, created=now(),
                        old=base["policies"].get(patch["key"]), evidence=evidence,
                        risk="high" if self.scope != "user" or patch["key"].startswith("runtime.")
                        or patch["key"] in base["policies"] else "normal",
                        status="proposed", evaluations=[], endorsements=[author])
            data["items"][item["id"]] = item
            save(self.path, data)
            return item

    def pair(self, key):
        data = self.read()
        item = data["items"][key]
        head = data["versions"][-1]
        if item["base"] != head["version"] or item["status"] not in ("proposed", "inconclusive"):
            raise ValueError("候选已处理或基线冲突")
        return head["policies"], updated(head["policies"], item["patch"])

    def assessed(self, key, pair, report):
        # Called only in the evaluator process, never by a remote action.
        with locked(self.path):
            if self.pair(key) != pair or report["requested_scope"] != self.scope:
                raise ValueError("评估基线或范围已变化")
            data = self.read()
            item = data["items"][key]
            for arm, policies in zip(("baseline", "candidate"), pair):
                if report["versions"][arm]["policies"] != digest(encode(policies)):
                    raise ValueError("评估报告与策略不一致")
            summary = report["summary"]
            item["status"] = {"review": "review", "reject": "failed",
                              "inconclusive": "inconclusive"}[summary["decision"]]
            item["evaluations"].append(dict(time=now(), report=digest(report),
                **{k: report[k] for k in ("summary", "suite", "model", "versions", "repeats")}))
            save(self.path, data)
            return item

    def decide(self, action, key, actor, reason="", *, members=None, expected=None):
        with locked(self.path):
            data = self.read()
            versions = data["versions"]
            head = versions[-1]
            if action == "rollback":
                target = int(key)
                if expected != head["version"] or not 1 <= target < len(versions):
                    raise ValueError("回滚目标或当前版本错误")
                policies = versions[target-1]["policies"]
                if policies == head["policies"]:
                    raise ValueError("回滚无变化")
                reason = f"rollback v{target}"
            else:
                item = data["items"][key]
                if item["status"] not in ("proposed", "review", "inconclusive"):
                    raise ValueError("已处理")
                if action == "reject":
                    if not reason.strip() or len(reason) > 500 or SECRET.search(reason):
                        raise ValueError("需要有效的拒绝理由")
                    item.update(status="rejected", reviewer=actor, reviewed=now(), rejection=reason)
                    save(self.path, data)
                    return item
                if head["version"] != item["base"]:
                    raise ValueError("基线冲突，请重新提案评估")
                if action == "endorse" and self.scope != "user":
                    if actor not in item["endorsements"]:
                        item["endorsements"].append(actor)
                    save(self.path, data)
                    return item
                if action != "approve" or item["status"] != "review":
                    raise ValueError("必须通过独立评估后才能审核")
                if self.scope != "user":
                    if actor.split("/")[1] == item["author"].split("/")[1]:
                        raise PermissionError("不可自审")
                    valid = set(item["endorsements"]) & set(members or ())
                    if len({a.split("/")[1] for a in valid}) < 2 or (
                            self.scope == "global" and len({a.split("/")[0] for a in valid}) < 2):
                        raise ValueError("独立成员或项目确认不足")
                policies = updated(head["policies"], item["patch"])
                reason = item["patch"]["reason"]
                item.update(status="published", reviewer=actor, reviewed=now())
            row = dict(version=len(versions)+1, parent=len(versions), policies=policies,
                       reviewer=actor, time=now(), reason=reason, action=action, target=key)
            versions.append(row)
            save(self.path, data)
            return row


def encode(policies):
    return {"rsi." + k: str(v) for k, v in policies.items()}

