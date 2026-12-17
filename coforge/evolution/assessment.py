"""Evaluate frozen scope snapshots, retaining private reports on the evaluator host."""
import json
from pathlib import Path
import tempfile

from .store import encode
from ..harness import digest
from ..team.server import save


async def assess(client, model, journal, key, suite):
    from ..evaluation.benchmark import compare
    pair = journal.pair(key)
    cases = json.loads(Path(suite).read_text(encoding="utf-8-sig"))
    with tempfile.TemporaryDirectory() as folder:
        paths = []
        for i, policies in enumerate(pair):
            path = Path(folder) / f"{i}.json"
            save(path, [dict(version=2, parent=1, source="rsi", reason="isolated comparison",
                             policies=encode(policies))])
            paths.append(path)
        report = await compare(client, model, cases, *paths, scope=journal.scope)
    save(journal.path.parent / "reports" / (digest(report) + ".json"), report)
    return journal.assessed(key, pair, report)

