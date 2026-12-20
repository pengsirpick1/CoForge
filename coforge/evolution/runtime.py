import json
import re

from .assessment import assess
from .controller import SkillReleaseController
from .evaluator import SkillEvaluator
from ..trajectory.review import Review
from .store import Journal, SCOPES, SKILL_LIMIT, check_snapshot, layer_size, locked, validate_patch
from ..memory.store import digest
from ..team.server import load, save

HELP = """/trace list | /trace 查看标注流程\n/rsi propose | drafts | submit 草稿ID
/rsi list user|project|global | test 个人候选ID
/rsi endorse project|global ID | approve 范围 ID | reject 范围 ID 理由
/rsi rollback 范围 目标版本 当前版本 | sync"""


class Evolution:
    def __init__(self, agent, suite=None, auto_test=False):
        self.agent = agent
        self.suite = suite
        self.auto_test = auto_test
        self.trace = Review(self)
        root = agent.transcript.path.parent.parent.parent
        self.home = root / "evolution" / digest(agent.memory.store.actor)
        if self.home.resolve().is_relative_to(agent.workspace.root):
            raise ValueError("RSI 存储须在工作区外")
        self.personal = Journal(self.home / "user.json", "user")
        self.evaluator = SkillEvaluator(agent.client, agent.model, self.personal)
        self.release = SkillReleaseController(self.personal, agent.memory.store.actor)
        self.cache = self.home / "shared.json"
        self.stage()

    def heads(self):
        heads = load(self.cache, {})
        heads["user"] = self.personal.head()
        for scope in SCOPES:
            heads.setdefault(scope, dict(version=1, policies={}))
        return heads

    def stage(self):
        agent = self.agent
        agent.harness.stage(self.heads(), len(agent.history))
        if len(agent.history) == 1:
            agent.history[0] = dict(role="system", content=agent._assemble_prompt().text)

    async def post(self, body):
        if self.agent.team is None:
            raise ValueError("共享操作需要 --team")
        return await self.agent.team.post("rsi", body)

    async def sync(self):
        heads = await self.post({"op": "heads"})
        if set(heads) != {"project", "global"}:
            raise ValueError("共享快照不合法")
        with locked(self.cache):
            previous = self.heads()
            for scope, row in heads.items():
                prev = previous[scope]
                if (type(row["version"]) is not int or row["version"] < prev["version"]
                        or (row["version"] == prev["version"] and row != prev)):
                    raise ValueError("共享版本回退或冲突")
                if not isinstance(row["policies"], dict) or layer_size(row["policies"]) > SKILL_LIMIT:
                    raise ValueError("共享快照超出预算")
                for key, value in row["policies"].items():
                    if value is None:
                        raise ValueError("快照不能包含删除指令")
                    check_snapshot(key, value)
            if any(heads[s] != previous[s] for s in heads):
                save(self.cache, heads)

    async def close(self):
        self.trace.reset()

    async def command(self, args):
        if not args:
            return HELP + "\n" + self.agent.harness.report() + "\n" + self.agent.learning.report()
        op, *rest = args
        if self.agent.workspace.read_only and op not in ("list", "drafts"):
            raise ValueError("只读会话禁止进化操作")
        if op == "propose" and not rest:
            result = self.trace.propose()
            if self.auto_test and result["status"] == "proposed":
                result = await self.evaluator.evaluate(result["id"], self.suite)
        elif op == "drafts" and not rest:
            result = [load(p, {}) for p in (self.home / "drafts").glob("*.json")]
        elif op == "sync" and not rest:
            await self.sync()
            result = self.heads()
        elif op == "submit" and len(rest) == 1 and re.fullmatch("[a-f0-9]{32}", rest[0]):
            path = self.home / "drafts" / (rest[0] + ".json")
            draft = load(path, {})
            if draft.get("status") != "local_draft":
                raise ValueError("无此草稿或已经提交")
            if draft.get("schema") != 2 or not draft.get("evidence"):
                raise ValueError("旧草稿需重新标注")
            patch = draft["patch"]
            validate_patch(patch)
            self.trace.verify_saved(draft)
            result = await self.post(dict(op=op, scope=patch["scope"], base=draft["base"], patch=patch,
                                          draft=draft["id"]))
            save(path, dict(draft, status="submitted", remote=result["id"]))
        elif op == "test" and len(rest) == 1:
            if not self.suite:
                raise ValueError("请指定 --rsi-suite")
            self.trace.verify_saved(self.personal.read()["items"][rest[0]])
            result = await self.evaluator.evaluate(rest[0], self.suite)
        elif rest and rest[0] in SCOPES:
            scope, *params = rest
            body = dict(op=op, scope=scope)
            if op == "list" and not params:
                pass
            elif op in ("approve", "endorse") and len(params) == 1:
                body.update(id=params[0])
            elif op == "reject" and len(params) >= 2:
                body.update(id=params[0], reason=" ".join(params[1:]))
            elif op == "rollback" and len(params) == 2:
                body.update(id=params[0], base=int(params[1]))
            else:
                raise ValueError(HELP)
            if scope != "user":
                result = await self.post(body)
                if op in ("approve", "rollback"):
                    await self.sync()
            elif op == "list":
                result = self.personal.read()
            else:
                if op == "approve":
                    self.trace.verify_saved(self.personal.read()["items"][body["id"]])
                if op == "approve":
                    result = self.release.approve(body["id"], expected=body.get("base"))
                elif op == "reject":
                    result = self.release.reject(body["id"], body.get("reason", ""))
                else:
                    result = self.release.rollback(body["id"], expected=body.get("base"))
        else:
            raise ValueError(HELP)
        self.stage()
        return json.dumps(result, ensure_ascii=False, indent=2)

