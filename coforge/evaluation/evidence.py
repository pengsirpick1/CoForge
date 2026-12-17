"""Build bounded evidence from caller-authorized ledgers. No publishing authority."""
import json

REVIEWERS = {"user": "owner", "project": "project_publisher", "global": "platform_admin"}


def evidence(paths, ids, scope):
    """Callers supply only ACL-approved paths. Never accept model-provided counts."""
    wanted = set(ids)
    if scope not in REVIEWERS or not wanted:
        raise ValueError("需要作用域与非空证据")
    turns = {}
    for path in paths:
        with path.open(encoding="utf-8") as f:
            for line in f:
                row = json.loads(line)
                if row["kind"] == "turn" and row["id"] in wanted:
                    if row["id"] in turns and row != turns[row["id"]]:
                        raise ValueError("证据 ID 冲突")
                    turns[row["id"]] = row
    if wanted != turns.keys():
        raise ValueError("缺少可访问的执行证据")
    users = {r["actor"] for r in turns.values()}
    projects = {r["project"] for r in turns.values()}
    enough = {"user": len(users) == 1, "project": len(projects) == 1 and len(users) >= 2,
              "global": len(projects) >= 2 and len(users) >= 2}
    return dict(scope=scope, reviewer=REVIEWERS[scope], task_count=len(turns),
                distinct_users=len(users), distinct_projects=len(projects),
                coverage_sufficient=enough[scope], evidence=sorted(wanted))

