import asyncio
import json
import re

from .assessment import assess
from .meta import propose
from .store import Journal, SCOPES, check, locked
from ..memory.store import digest
from ..team.server import load, save

HELP = """/rsi propose | drafts | submit 草稿ID
/rsi list user|project|global | test 个人候选ID
/rsi endorse project|global ID | approve 范围 ID | reject 范围 ID 理由
/rsi rollback 范围 目标版本 当前版本 | sync"""


class Evolution:
    def __init__(self, agent, suite=None, auto=False, auto_test=False):
        self.agent = agent
        self.suite = suite
        self.auto = auto
        self.auto_test = auto_test
        self.task = None
        self.last = ""
        root = agent.transcript.path.parent.parent.parent
        self.home = root / "evolution" / digest(agent.memory.store.actor)
        if self.home.resolve().is_relative_to(agent.workspace.root):
            raise ValueError("RSI 存储须在工作区外")
        self.personal = Journal(self.home / "user.json", "user")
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
            agent.history[0] = dict(role="system", content=agent.harness.system(agent.template))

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
                for key, value in row["policies"].items():
                    check(key, value)
            if any(heads[s] != previous[s] for s in heads):
                save(self.cache, heads)

    def trigger(self):
        if not self.auto or self.agent.workspace.read_only or self.task and not self.task.done():
            return
        async def background():
            try:
                result = await propose(self)
                if self.auto_test and result["status"] == "proposed":
                    self.last = "评估中 " + result["id"]
                    result = await assess(self.agent.client, self.agent.model, self.personal,
                                          result["id"], self.suite)
                self.last = result["status"] + " " + result.get("id", "")
            except Exception as exc:
                self.last = "外循环未完成 " + type(exc).__name__
        self.task = asyncio.create_task(background())

    async def close(self):
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def command(self, args):
        if not args:
            return HELP + "\n" + self.agent.harness.report() + "\n" + self.last
        op, *rest = args
        if self.agent.workspace.read_only and op not in ("list", "drafts"):
            raise ValueError("只读会话禁止进化操作")
        if op == "propose" and not rest:
            if self.task and not self.task.done():
                raise ValueError("后台分析中")
            result = await propose(self)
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
            patch = draft["patch"]
            result = await self.post(dict(op=op, scope=patch["scope"], base=draft["base"], patch=patch,
                                          draft=draft["id"]))
            save(path, dict(draft, status="submitted", remote=result["id"]))
        elif op == "test" and len(rest) == 1:
            if self.auto_test and self.task and not self.task.done():
                raise ValueError("后台评估中，请稍后再试")
            if not self.suite:
                raise ValueError("请指定 --rsi-suite")
            result = await assess(self.agent.client, self.agent.model, self.personal, rest[0], self.suite)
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
                result = self.personal.decide(op, body["id"], self.agent.memory.store.actor,
                                              body.get("reason", ""), expected=body.get("base"))
        else:
            raise ValueError(HELP)
        if op == "list" and rest[0] != "user":
            save(self.home / (rest[0] + "-lessons.json"), [
                dict(patch=i["patch"], status=i["status"], rejection=i.get("rejection"),
                     decision=[e["summary"]["reason"] for e in i["evaluations"][-1:]])
                for i in result[-4:]])
        self.stage()
        return json.dumps(result, ensure_ascii=False, indent=2)

