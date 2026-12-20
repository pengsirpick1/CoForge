"""Authenticated shared review. Evaluation results have no HTTP write endpoint."""
from .store import Journal
from ..memory.store import digest
from ..team import identifier


def shared(root, scope, project):
    if scope == "project":
        return Journal(root / digest(identifier(project)) / "evolution.json", scope)
    if scope == "global":
        return Journal(root / "global-evolution.json", scope)
    raise ValueError("用户策略只在本机处理")


def dispatch(root, project, user, member, acl, body):
    op = body["op"]
    if op == "heads":
        return {s: shared(root, s, project).head() for s in ("global", "project")}
    scope = body["scope"]
    journal = shared(root, scope, project)
    actor = project + "/" + user
    if op == "submit":
        # 服务端仅接收匿名草稿引用，无法藉此读取或证明本地轨迹。
        ref = identifier(body["draft"])
        return journal.propose(body["patch"], body["base"], actor, [dict(draft=ref)],
                               ref)
    if op == "list":
        return list(journal.read()["items"].values())[-50:]
    key = body["id"]
    if op == "endorse":
        return journal.decide(op, key, actor)
    if op not in ("approve", "reject", "rollback"):
        raise ValueError("未知操作")
    if scope == "global":
        if member.get("platform_admin") is not True:
            raise PermissionError
    else:
        if member.get("publisher") is not True:
            raise PermissionError
        if op != "rollback":
            author = journal.read()["items"][key]["author"].split("/")[1]
            if author not in member.get("mentees", []):
                raise PermissionError
    members = {p + "/" + u for p, users in acl.items() for u in users if scope == "global" or p == project}
    return journal.decide(op, key, actor, body.get("reason", ""), members=members, expected=body.get("base"))

