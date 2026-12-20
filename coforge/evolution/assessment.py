"""Evaluate frozen scope snapshots, retaining private reports on the evaluator host."""
import json
from pathlib import Path
import tempfile

from .store import encode, locked
from ..harness import digest
from ..team.server import save
from ..evaluation.collector import now


async def assess(client, model, journal, key, suite):
    from ..evaluation.benchmark import compare, validate
    cases = json.loads(Path(suite).read_text(encoding="utf-8-sig"))
    validate(cases)
    holdout = digest(sorted(digest([c["prompt"].strip(), c["files"]])
                            for c in cases if c["split"] == "holdout"))
    # 先登记再调用模型，避免并发重放或中断后重复试探同一留出集。
    with locked(journal.path):
        pair = journal.pair(key)
        state = journal.read()
        item = state["items"][key]
        attempts = item.setdefault("attempts", [])
        if any(a["holdout"] == holdout for a in attempts):
            raise ValueError("该候选已使用此留出集，请更换独立任务")
        attempts.append(dict(time=now(), suite=digest(cases), holdout=holdout, model=model))
        save(journal.path, state)
    with tempfile.TemporaryDirectory() as folder:
        paths = []
        for i, policies in enumerate(pair):
            path = Path(folder) / f"{i}.json"
            save(path, [dict(version=2, parent=1, source="rsi", reason="isolated comparison",
                             policies=encode(policies))])
            paths.append(path)
        report = await compare(client, model, cases, *paths, scope=journal.scope)
    report.update(candidate_id=key, base=item["base"], skill=item["patch"]["key"],
                  evidence=digest(item["evidence"]))
    save(journal.path.parent / "reports" / (digest(report) + ".json"), report)
    return journal.assessed(key, pair, report)

