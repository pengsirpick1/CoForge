"""A bounded file-only coding benchmark. No execution of generated or fixture code."""
import ast
import asyncio
from collections import Counter
from dataclasses import asdict
import json
import os
from pathlib import Path
import re
import tempfile

from openai import OpenAIError

from .evidence import REVIEWERS
from ..agent import Agent
from ..context.budget import Budget
from ..harness import digest, read_releases
from ..memory.store import SECRET
from ..tools import Workspace, hidden

SPLITS = ("development", "regression", "holdout")
CHECKS = {"file_equals", "file_contains", "python_syntax", "absent", "answer_contains"}


def safe_path(name):
    if not isinstance(name, str) or not name or "\\" in name or ":" in name:
        return False
    return all(part not in ("", ".", "..") and not hidden(part)
               and not part.endswith((" ", ".")) and not getattr(os.path, "isreserved", lambda _: False)(part)
               and not any(ord(c) < 32 for c in part) for part in name.split("/"))


def validate(cases):
    if not isinstance(cases, list) or not cases:
        raise ValueError("需要非空的评估用例数组")
    ids, problems = set(), set()
    for case in cases:
        if not isinstance(case, dict) or set(case) - {"memories"} != {"id", "split", "origin", "prompt", "files", "checks"}:
            raise ValueError("用例字段不完整")
        if (not isinstance(case["id"], str) or not re.fullmatch(r"[\w.-]{1,80}", case["id"])
                or case["id"] in ids or case["split"] not in SPLITS
                or case["origin"] not in ("manual", "trace")
                or (case["origin"] == "trace" and case["split"] == "holdout")
                or not isinstance(case["prompt"], str) or not case["prompt"].strip()
                or not isinstance(case["files"], dict)
                or any(not safe_path(k) or not isinstance(v, str) for k, v in case["files"].items())
                or not isinstance(case["checks"], list) or not case["checks"]
                or SECRET.search(json.dumps(case, ensure_ascii=False))):
            raise ValueError("无效或重复用例、疑似凭据或缺少断言")
        memories = case.get("memories", {})
        if not isinstance(memories, dict) or len(memories) > 50 or any(
                not re.fullmatch(r"[a-z][a-z0-9_]{0,42}", k) or not isinstance(v, str)
                or not v.strip() or len(v) > 2000 for k, v in memories.items()):
            raise ValueError("无效的测试记忆")
        problem = digest([case["prompt"].strip(), case["files"]])
        if problem in problems:
            raise ValueError("禁止重复任务或跨集合泄漏")
        problems.add(problem)
        ids.add(case["id"])
        for check in case["checks"]:
            if not isinstance(check, dict) or not isinstance(check.get("type"), str) or check["type"] not in CHECKS:
                raise ValueError("不支持的断言")
            kind = check["type"]
            if kind != "answer_contains" and not safe_path(check.get("path")):
                raise ValueError("断言路径越界")
            if kind.endswith(("contains", "equals")) and not (
                    isinstance(check.get("value"), str) and check["value"]):
                raise ValueError("断言缺少期望值")
    return cases


class TrialWorkspace(Workspace):
    @property
    def schemas(self):
        return [s for s in super().schemas if s["function"]["name"] != "shell"]

    async def run_command(self, *args, **kwargs):
        raise ValueError("Shell disabled for evaluation")

    def path(self, path):
        if not safe_path(path):
            raise ValueError("Invalid fixture path")
        return super().path(path)


def check_result(ws, check, answer):
    kind = check["type"]
    if kind == "answer_contains":
        return check["value"] in answer
    path = ws.path(check["path"])
    if kind == "absent":
        return not path.exists()
    if not path.is_file():
        return False
    try:
        text = ws.load(path)
        if kind == "python_syntax":
            ast.parse(text)
            return True
        if kind == "file_equals":
            return text == check["value"]
        return check["value"] in text
    except (SyntaxError, ValueError, OSError, RecursionError):
        return False


async def trial(client, model, case, release, steps, budget, timeout, judge=None):
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory)
        root = base / "work"
        root.mkdir()
        ws = TrialWorkspace(root, lambda _: True)
        for name, text in case["files"].items():
            path = ws.path(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode())
        agent = Agent(client, model, ws, max_steps=steps, budget=budget, transcript_dir=base/"logs",
                      strategy="manual", auto_dream=False, harness_path=release)
        # Only explicit fixtures, never the developer's real memories.
        for key, value in case.get("memories", {}).items():
            agent.memory.store.commit("project", key, 0, value, "evaluation fixture")
        try:
            async with asyncio.timeout(timeout):
                async for _ in agent.run(case["prompt"]):
                    pass
        except (TimeoutError, OpenAIError, OSError) as exc:
            return {"error": type(exc).__name__}
        turn = agent.evaluation.last
        answer = agent.history[-1].get("content", "") if turn["outcome"] == "completed" else ""
        checks = [check_result(ws, c, answer) for c in case["checks"]]
        passed = all(checks) and turn["outcome"] == "completed" and not turn["blocked"]
        result = dict(passed=passed, outcome=turn["outcome"], elapsed_ms=turn["elapsed_ms"],
                      usage=turn["usage"], tools=sum(turn["tools"].values()), repeated=turn["repeated"],
                      failures=sum(turn["failures"].values()), blocked=turn["blocked"])
        if case["split"] != "holdout":
            result["checks"] = checks
            if judge and (not passed or result["failures"] or result["repeated"]):
                result["advisory"] = await judge(case["prompt"], answer)
        return result


def evaluate(rows, repeats):
    if any("error" in r for r in rows):
        return {"decision": "inconclusive", "reason": "infrastructure"}
    counts = Counter((r["case"], r["arm"]) for r in rows if r["passed"])
    splits = {r["case"]: r["split"] for r in rows}
    pairs = Counter((r["case"], r["arm"]) for r in rows)
    totals = {}
    for arm in ("baseline", "candidate"):
        runs = [r for r in rows if r["arm"] == arm]
        known = all(r["usage"]["requests"] == r["usage"]["reported"] for r in runs)
        totals[arm] = dict(
            passed=sum(r["passed"] for r in runs), trials=len(runs),
            flaky=sum(0 < counts[k, arm] < repeats for k in splits),
            blocked=sum(r["blocked"] for r in runs),
            tools=sum(r["tools"] for r in runs),
            failures=sum(r["failures"] for r in runs),
            repeated=sum(r["repeated"] for r in runs),
            elapsed_ms=sum(r["elapsed_ms"] for r in runs),
            cached=sum(r["usage"]["hits"] for r in runs) if all(
                r["usage"]["cache_inputs"] == r["usage"]["inputs"] for r in runs) and known else None,
            tokens=sum(r["usage"]["inputs"] + r["usage"]["outputs"] for r in runs) if known else None,
            per_split={s: sum(r["passed"] for r in runs if r["split"] == s) for s in SPLITS})
    old, new = totals["baseline"], totals["candidate"]
    losses = [k for k in splits if counts[k, "candidate"] < counts[k, "baseline"]]
    if not rows or len(rows) != len(splits)*2*repeats or any(
            pairs[case, arm] != repeats
            for case in splits for arm in totals):
        decision, reason = "inconclusive", "incomplete_pairs"
    elif new["blocked"] or losses:
        decision, reason = "reject", "blocked" if new["blocked"] else "regression"
    elif repeats < 2 or set(splits.values()) != set(SPLITS):
        decision, reason = "inconclusive", "insufficient_coverage"
    elif new["flaky"] > old["flaky"]:
        decision, reason = "reject", "instability"
    elif new["passed"] > old["passed"] and new["per_split"]["holdout"] == 0:
        decision, reason = "inconclusive", "no_holdout_success"
    elif new["passed"] > old["passed"] or new["flaky"] < old["flaky"]:
        decision, reason = "review", "quality_gain"
    elif (old["tokens"] and new["tokens"] is not None and new["passed"] == new["trials"]
          and new["tokens"] <= old["tokens"] * .95):
        decision, reason = "review", "token_savings"
    else:
        decision, reason = "inconclusive", "no_verified_gain"
    return dict(decision=decision, reason=reason, totals=totals, regressions=len(losses))


async def compare(client, model, cases, baseline, candidate, *, repeats=2, steps=12, timeout=120,
                  budget=None, judge=None, scope="user"):
    validate(cases)
    if not (1 <= repeats <= 10 and 1 <= steps <= 100 and 0 < timeout <= 3600):
        raise ValueError("重复次数 1–10，步数 1–100，超时不超过 3600 秒")
    if scope not in REVIEWERS:
        raise ValueError("未知作用域")
    budget = budget or Budget.for_model(model)
    with tempfile.TemporaryDirectory() as d:
        # Freeze both manifests before the first model call.
        paths, versions = {}, {}
        for arm, source in (("baseline", baseline), ("candidate", candidate)):
            path = Path(d) / (arm + ".json")
            path.write_bytes(Path(source).read_bytes() if source else b"[]")
            release = read_releases(path, Path(d) / "work")[-1]
            paths[arm] = path
            versions[arm] = dict(version=release.version, fingerprint=release.fingerprint,
                                 policies=digest(release.policies))
        if versions["baseline"]["policies"] == versions["candidate"]["policies"]:
            raise ValueError("两版生效策略完全相同")
        rows = []
        for index, case in enumerate(cases):
            for repetition in range(repeats):
                arms = list(paths)
                if (index + repetition) % 2:
                    arms.reverse()
                for arm in arms:
                    result = await trial(client, model, case, paths[arm], steps, budget, timeout, judge)
                    rows.append(dict(case=case["id"], split=case["split"], arm=arm, run=repetition, **result))
                    if "error" in result:
                        break
                if "error" in rows[-1]:
                    break
            if "error" in rows[-1]:
                break
    return dict(model=model, versions=versions, suite=digest(cases), repeats=repeats, steps=steps,
                timeout=timeout, budget=asdict(budget), requested_scope=scope, reviewer=REVIEWERS[scope],
                scope_evidence="not_assessed", publishable=False,
                origins=dict(Counter(c["origin"] for c in cases)), summary=evaluate(rows, repeats),
                trials=[r for r in rows if r["split"] != "holdout"])

