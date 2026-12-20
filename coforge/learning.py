"""每个会话只有一个沉淀调度器。队列仅保存轮次和原因，不复制轨迹。"""
from contextlib import contextmanager
import json

from .hooks import Phase

DREAM_TURNS = 6


class LearningSchedule:
    def __init__(self, agent):
        self.agent = agent
        self.completed = 0
        self.running = None
        self.pending = {}
        self.last_turn = None
        self.notice = ""
        agent.hooks.register(Phase.TURN_END, self.on_turn_end)

    @property
    def can_dream(self):
        return (self.agent.auto_dream and not self.agent.evolution
                and not self.agent.workspace.read_only and self.completed >= DREAM_TURNS
                and not self.agent.memory.dream.proposals and not self.running
                and self.agent.evaluation.active is None)

    @contextmanager
    def reserve(self, name):
        # 不排队重放付费操作。失败或取消后释放占用，保留未处理信号。
        if self.running or self.agent.evaluation.active is not None:
            raise ValueError("任务或经验整理正在进行，请稍后再试")
        self.running = name
        try:
            yield
        finally:
            self.running = None

    async def on_turn_end(self, event):
        ledger = self.agent.evaluation
        row = ledger.last
        if not row or row["id"] != event.turn_id or event.turn_id == self.last_turn:
            return
        self.last_turn = event.turn_id
        self.notice = ""
        # 引用窗口与 /trace select 一致，过期时只移除待处理提示。
        active = {item["id"] for item in ledger.recent}
        self.pending = {key: item for key, item in self.pending.items() if key in active}
        if self.agent.evolution:
            trace = self.agent.evolution.trace
            if trace.selection and int(trace.selection[0]) <= ledger.count - len(ledger.recent):
                trace.reset()
        if self.agent.workspace.read_only or event.outcome == "interrupted":
            return
        if event.outcome == "completed":
            self.completed += 1
        if self.agent.evolution and row["triggers"]:
            self.notice = self.enqueue(row["triggers"])

    def enqueue(self, reasons):
        ledger = self.agent.evaluation
        key = ledger.last["id"]
        number = ledger.count
        fresh = key not in self.pending
        item = self.pending.setdefault(key, dict(number=number, reasons=[]))
        item["reasons"] = sorted(set(item["reasons"]).union(reasons))
        if not fresh:
            return ""
        return f"\n发现可分析的轨迹，使用 /trace show {number} 查看，/trace select {number} 选择。尚未发送。"

    def feedback(self, label):
        ledger = self.agent.evaluation
        if (not self.agent.evolution or self.agent.workspace.read_only or not ledger.last
                or ledger.last["outcome"] == "interrupted"):
            return ""
        item = self.pending.get(ledger.last["id"])
        if item:
            item["reasons"] = [r for r in item["reasons"] if not r.startswith("user_")]
        if label == "pass":
            if item and not item["reasons"]:
                self.resolve(ledger.last["id"])
            return ""
        return self.enqueue(["user_" + label])

    def resolve(self, turn_id):
        self.pending.pop(turn_id, None)

    def report(self):
        engine = self.agent.evolution
        trace = engine.trace if engine else None
        state = "idle"
        if trace and trace.confirmed:
            if trace.confirmed["annotation"]["kind"] == "skill":
                state = "skill_confirmed"
            elif trace.confirmed["id"][:10] in self.agent.memory.dream.proposals:
                state = "memory_pending"
        elif trace and trace.overflow:
            state = "merge_available"
        elif trace and trace.draft:
            state = "awaiting_confirmation"
        elif trace and trace.preview:
            state = "previewed"
        elif trace and trace.selection:
            state = "selected"
        return json.dumps(dict(completed_since_dream=self.completed, running=self.running,
                               idle_dream_eligible=self.can_dream, memory_pending=len(self.agent.memory.dream.proposals),
                               trace_state=state, trace_enabled=bool(engine) and not self.agent.workspace.read_only,
                               review=list(self.pending.values())), ensure_ascii=False, indent=2)
