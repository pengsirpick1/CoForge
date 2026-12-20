"""A single atomically replaced journal per scope. Never trust client verdicts."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
from uuid import uuid4

from ..evaluation.collector import now
from ..harness import digest, skills
from ..memory.store import SECRET
from ..team.server import load, save

SKILL_LIMIT = 6000
SCOPES = ("global", "project", "user")
LIMITS = {"runtime.parallel_reads": (1, 8), "runtime.memory_tokens": (256, 4000)}


def check_snapshot(key, value):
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


def check(key, value):
    check_snapshot(key, value)
    if not key.startswith("skill."):
        raise ValueError("RSI 仅允许 Skill")


def validate_patch(p):
    if not isinstance(p, dict) or set(p) != {"scope", "key", "value", "cause", "reason", "uncertainty"} or p["scope"] not in SCOPES:
        raise ValueError("候选字段不合法")
    value = p["value"]
    if value is not None:
        if not isinstance(value, dict) or set(value) != {"title", "when", "steps", "verification", "limitations"}:
            raise ValueError("需要结构化 Skill")
        if not isinstance(value["title"], str) or not value["title"].strip():
            raise ValueError("需要 Skill 标题")
        for field in ("when", "steps", "verification", "limitations"):
            parts = value[field]
            if not isinstance(parts, list) or not parts or any(not isinstance(t, str) or not t.strip() for t in parts):
                raise ValueError("适用条件、步骤、验证和边界均需非空文本")
        value = json.dumps(value, sort_keys=True, ensure_ascii=False)
    check(p["key"], value)
    for text in (p["reason"], p["cause"], p["uncertainty"]):
        if not isinstance(text, str) or not text.strip() or len(text) > 500 or SECRET.search(text):
            raise ValueError("归因、理由或不确定性说明不合法")


class LayerFull(ValueError):
    """新增会越过层预算，必须另行预览后才能考虑合并。"""


def layer_size(policies):
    return len(json.dumps(policies, ensure_ascii=False))


def structured(text):
    # 历史版本允许纯文本，不能依据相似度擅自将其视为同一流程。
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if isinstance(data, dict) and all(isinstance(data.get(k), list)
                                      for k in ("when", "steps", "verification", "limitations")):
        return data
    return None


def procedure(value):
    return {k: v for k, v in value.items() if k != "title"}


def updated(policies, patch):
    validate_patch(patch)
    result = skills(policies)
    key, value = patch["key"], patch["value"]
    adding = key not in result
    if value is not None:
        for name, text in result.items():
            previous = structured(text)
            if name != key and previous and procedure(previous) == procedure(value):
                raise ValueError(f"同层已有相同流程 {name}，无需重复新增")
        value = json.dumps(value, sort_keys=True, ensure_ascii=False)
    if result.get(key) == value:
        raise ValueError("策略没有变化")
    if value is None:
        del result[key]
    else:
        result[key] = value
    if layer_size(result) > SKILL_LIMIT:
        if adding:
            raise LayerFull("新增 Skill 会超过单层容量")
        raise ValueError("修订后仍超出单层容量，请精简或保留原版")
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


def validate_candidate(item):
    validate_patch(item["patch"])
    if not item.get("evidence") or item.get("schema") != 2:
        raise ValueError("旧候选需重新标注和评估")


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
            validate_patch(patch)
            if not evidence:
                raise ValueError("缺少轨迹标注")
            if draft:
                for prior in data["items"].values():
                    if prior.get("draft") == draft and prior["author"] == author:
                        if prior["patch"] != patch or prior["base"] != version:
                            raise ValueError("重复提交内容不一致")
                        return prior
            if type(version) is not int or version != base["version"] or patch["scope"] != self.scope:
                raise ValueError("候选基线已变更或范围不匹配")
            updated(base["policies"], patch)
            item = dict(id=uuid4().hex, schema=2, draft=draft, author=author, patch=patch, base=version, created=now(),
                        old=base["policies"].get(patch["key"]), evidence=evidence,
                        risk="high" if self.scope != "user"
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
        validate_candidate(item)
        return skills(head["policies"]), updated(head["policies"], item["patch"])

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
                policies = skills(versions[target-1]["policies"])
                if policies == skills(head["policies"]):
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
                validate_candidate(item)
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

