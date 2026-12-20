"""Local per-session turn ledger. No raw prompts, tool arguments or output."""
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
import json
from time import perf_counter
from uuid import uuid4

from ..hooks import HookEvent, Phase
from ..memory.store import SECRET
from ..tools import ToolFailure

BATCH = 10
COUNTERS = ("requests", "reported", "inputs", "outputs", "hits", "misses", "cache_inputs")


def now():
    return datetime.now(timezone.utc).isoformat()


class Turn:
    def __init__(self, agent):
        self.start = perf_counter()
        self.id = uuid4().hex
        self.steps = []
        self.reason = ""
        self.step_start = None
        self.tool_names = {t["function"]["name"] for t in agent.workspace.schemas} | {
            "tool_search", "tool_execute", "read_result", "read_transcript", "memory_read"}
        self.first = len(agent.transcript.offsets) + 1
        self.before = {key: getattr(agent.usage, key) for key in COUNTERS}
        self.runtime = agent._runtime()
        self.tools = Counter()
        self.seen = set()
        self.failed = Counter()
        self.repeated = self.blocked = self.cancelled = self.compactions = self.steering = 0
        self.calls = {}
        self.outcome = "interrupted"

    async def start_step(self, hooks):
        await self.end_step(hooks, "continued")
        self.step_start = perf_counter()
        self.steps.append(dict(number=len(self.steps)+1, attempts=0))
        await hooks.emit(HookEvent(Phase.STEP_START, turn_id=self.id, step=len(self.steps)))

    async def end_step(self, hooks, outcome):
        if self.step_start is None:
            return
        current = self.steps[-1]
        current.update(outcome=outcome, elapsed_ms=round((perf_counter()-self.step_start)*1000))
        self.step_start = None
        await hooks.emit(HookEvent(Phase.STEP_END, turn_id=self.id, step=current["number"],
                                   outcome=outcome, attempts=current["attempts"],
                                   reason=self.reason or current.get("recovery", outcome)))

    def record(self, message, source):
        if source == "user":
            self.steering += 1
        for call in message.get("tool_calls", []):
            fn = call["function"]
            name = fn["name"]
            if name == "tool_execute":
                try:
                    name = json.loads(fn["arguments"])["name"]
                except (ValueError, KeyError, TypeError):
                    pass
            if not isinstance(name, str) or name not in self.tool_names:
                name = "unrecognized"
            self.calls[call["id"]] = name
            self.tools[name] += 1
            signature = sha256((name + "\0" + fn["arguments"]).encode(errors="replace")).digest()
            self.repeated += signature in self.seen
            self.seen.add(signature)
        if message["role"] == "tool" and isinstance(message["content"], ToolFailure):
            content = message["content"]
            if content.startswith("Cancelled by user"):
                self.cancelled += 1
            elif content.startswith(("Blocked by", "Denied by", "Error: tool not exposed",
                                     "Error: Direct MCP tool not exposed")):
                self.blocked += 1
            else:
                self.failed[self.calls.get(message["tool_call_id"], "unknown")] += 1

    def finish(self, agent):
        usage = {k: getattr(agent.usage, k) - v for k, v in self.before.items()}
        team = getattr(agent.team, "config", None)
        store = agent.memory.store
        project = team.project if team else store.project
        namespace = team.endpoint.rsplit("/v1/", 1)[0] if team else "local"
        def tag(value):
            return sha256(value.encode()).hexdigest()[:24]
        return dict(kind="turn", id=self.id, steps=self.steps, reason=self.reason or self.outcome, time=now(), model=agent.model,
                    actor=tag(namespace + "/" + store.actor), project=tag(namespace + "/" + project), session=store.session,
                    first=self.first, last=len(agent.transcript.offsets),
                    runtime_start=self.runtime, runtime_end=agent._runtime(),
                    elapsed_ms=round((perf_counter()-self.start)*1000), usage=usage,
                    outcome=self.outcome, tools=dict(self.tools), repeated=self.repeated,
                    failures=dict(self.failed), blocked=self.blocked, cancelled=self.cancelled,
                    steering=max(0, self.steering-1), compactions=self.compactions)


class Ledger:
    def __init__(self, transcript):
        self.transcript = transcript
        self.path = transcript.path.with_name("evaluation.jsonl")
        self.last = self.active = None
        self.count = 0
        self.recent = []
        self.warning = None

    def write(self, row):
        with self.path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(row, ensure_ascii=False) + "\n")

    def finish(self, agent):
        turn, self.active = self.active, None
        row = turn.finish(agent)
        self.count += 1
        self.recent.append(row)
        self.recent = self.recent[-BATCH:]
        triggers = []
        if self.count % BATCH == 0:
            triggers.append("batch")
        if row["outcome"] == "error":
            triggers.append("execution_error")
        if any(sum(r["failures"].get(tool, 0) for r in self.recent) >= 2 for tool in row["failures"]):
            triggers.append("repeated_tool_failure")
        if row["blocked"]:
            triggers.append("blocked")
        row["triggers"] = triggers
        row["evidence"] = [r["id"] for r in self.recent] if triggers else []
        self.last = row
        try:
            self.write(row)
        except OSError:
            self.warning = "评估日志写入失败，主循环继续"

    def command(self, args):
        if not args:
            return json.dumps(dict(path=str(self.path), turns=self.count, warning=self.warning,
                                   last=self.last), ensure_ascii=False, indent=2)
        if not self.last:
            raise ValueError("当前会话尚无可标记的任务")
        if args in (["pass"], ["fail"], ["correction"]):
            self.write(dict(kind="feedback", time=now(), turn=self.last["id"], label=args[0],
                            triggers=[] if args == ["pass"] else ["user_" + args[0]]))
            return "已记录反馈 " + args[0]
        if args == ["draft"]:
            row = self.last
            users = [u["text"] for u in self.transcript.users(row["last"]) if u["record"] >= row["first"]]
            prompt = "\n\n".join(users)
            if not prompt or SECRET.search(prompt):
                raise ValueError("缺少有效提问或疑似含凭据，不生成草稿")
            draft = dict(id=row["id"], split="development", origin="trace", prompt=prompt,
                         files={}, checks=[])
            target = self.path.with_name(row["id"] + ".draft.json")
            with target.open("x", encoding="utf-8") as f:
                json.dump(draft, f, ensure_ascii=False, indent=2)
            return f"仅本地草稿，审阅脱敏并补齐初始文件与断言后再纳入评估集 {target}"
        raise ValueError("用法 /eval [pass|fail|correction|draft]")

