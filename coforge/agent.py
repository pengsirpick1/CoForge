import asyncio
from contextlib import aclosing
import json
import httpx
from pathlib import Path
from time import monotonic
from collections.abc import AsyncIterator
from typing import NamedTuple

from openai import AsyncOpenAI, BadRequestError, OpenAIError

from .evaluation.collector import Ledger, Turn
from .learning import LearningSchedule
from .harness import Harness, digest
from .context import responses
from .context.manager import ContextManager, DEFAULT_THRESHOLD
from .context.budget import Budget, Breakdown, UsageMonitor
from .context.compaction import Recovery, overflow, threshold, validate_groups
from .context.artifacts import RESULT_SCHEMA
from .context.pruning import IDLE_SECONDS, Pruning
from .context.summary import CONTINUE, summarize
from .context.transcript import READ_SCHEMA, Transcript
from .scheduler import batches, execute_batch
from .runtime import Progress, failure_reason, open_stream
from .hooks import HookEvent, Hooks, Phase
from .tools import ToolFailure, Workspace
from .memory import COMMANDS, SCHEMA, Memory, MemoryStore
from .prompt import (SECTION_VERSION, PromptAssembler, PromptSection, core_sections,
                     memory_context, project_instructions, skill_context, tool_context)


class Event(NamedTuple):
    kind: str
    value: str = ""


class HookFeedback(str):
    """Keep the source separate even when a user types the same prefix."""


class Agent:
    def __init__(self, client: AsyncOpenAI, model: str, workspace: Workspace, max_steps=20,
                 *, hooks=None, tool_threshold=DEFAULT_THRESHOLD, budget=None, transcript_dir=None,
                 strategy="project", memory_root=None, actor=None, auto_dream=True,
                 harness_path=None, tool_api="auto", rsi=False, rsi_suite=None, rsi_auto=False,
                 rsi_auto_test=False):
        self.usage = UsageMonitor(budget or Budget.for_model(model))
        threshold(self.usage.budget, strategy)
        self.strategy = strategy
        self.recovery = Recovery()
        self.harness = Harness(harness_path, workspace.root)
        self.template = ""
        self.tool_digest = None
        native = tool_api == "responses" or (tool_api == "auto" and model == "deepseek-flash"
                                             and client.base_url.host == "api.deepseek.com")
        self.context = ContextManager(tool_threshold, window=self.usage.budget.window, native=native)
        self.hooks = hooks or Hooks()
        self.client = client
        self.model = model
        self.workspace = workspace
        self.max_steps = max_steps
        self.pending = []
        self.team = None
        self.prompt = PromptAssembler()
        self.prompt_snapshot = self._assemble_prompt()
        self.history = [{"role": "system", "content": self.prompt_snapshot.text}]
        self.transcript = Transcript(transcript_dir)
        if memory_root is None and transcript_dir:
            memory_root = Path(transcript_dir) / "memory"
        self.memory = Memory(MemoryStore(workspace, self.transcript, root=memory_root, actor=actor),
                             self.transcript)
        self.auto_dream = auto_dream and not workspace.read_only and not (rsi or rsi_auto or rsi_suite)
        self.artifact_records = {}
        self.evolution = None
        if rsi_auto_test and not (rsi_auto and rsi_suite):
            raise ValueError("自动评估需要 --rsi-auto 和 --rsi-suite")
        if rsi or rsi_suite or rsi_auto:
            from .evolution.runtime import Evolution
            self.evolution = Evolution(self, rsi_suite, rsi_auto_test)
        self.record_ids = [self.transcript.append("system", self.history[0])]
        self.projection = None
        self.compacted = False
        self.pruning = Pruning()
        self.last_reply = None
        self.evaluation = Ledger(self.transcript)
        self.learning = LearningSchedule(self)

    def _append(self, message, source=None, execution=None):
        status = None
        if message["role"] == "tool":
            status = "failed_or_cancelled" if isinstance(message["content"], ToolFailure) else "success"
        self.record_ids.append(self.transcript.append(source or message["role"], message, status=status, execution=execution,
                                                      runtime=self._runtime() if message["role"] == "user" else None))
        self.history.append(message)
        if self.evaluation.active:
            self.evaluation.active.record(message, source or message["role"])
        if message["role"] == "assistant":
            self.last_reply = monotonic()

    def _runtime(self):
        return {"skills": list(self.harness.selected), "layers": self.harness.layer_versions(), "base_version": self.harness.base.version, "active_version": self.harness.active.version,
                "release": self.harness.active.fingerprint, "memory_revision": self.memory.revision,
                "cache_epoch": self.harness.epoch, "tools": self.tool_digest}

    def _assemble_prompt(self, *, rebuild=False):
        sections = [PromptSection(name, content, f"coforge.prompt.sections.{name}", SECTION_VERSION)
                    for name, content in core_sections()]
        policy = self.harness.prompt_policy(rebuild=rebuild)
        sections.append(PromptSection(
            "project.instructions", project_instructions(policy), "coforge.harness",
            self.harness.prompt_policy_version(rebuild=rebuild), scope="project", injection="system"))
        selected = getattr(getattr(self, "memory", None), "selected", ())
        revision = getattr(getattr(self, "memory", None), "revision", 0)
        sections.append(PromptSection(
            "memory.context", memory_context(selected, revision), "coforge.memory",
            f"revision:{revision}", cacheable=False, scope="user/project", injection="conversation"))
        sections.append(PromptSection(
            "skill.context", skill_context(getattr(self.harness, "selected", {}), self.harness.epoch),
            "coforge.harness.skills", f"epoch:{self.harness.epoch}", cacheable=False,
            scope="user/project/global", injection="conversation"))
        plan = self._plan()
        names = [schema["function"]["name"] for schema in plan.schemas]
        sections.append(PromptSection(
            "tool.capabilities", tool_context(names, plan.deferred), "coforge.context.manager",
            f"schemas:{len(names)}:{plan.deferred}", cacheable=False, scope="session", injection="tools"))
        environment = (f"Workspace root: {self.workspace.root}\n"
                       f"Shell: {self.workspace.shell}\n"
                       f"Read-only: {str(self.workspace.read_only).lower()}")
        sections.append(PromptSection("environment", environment, "coforge.workspace", "1",
                                      cacheable=False, scope="session", injection="system"))
        self.prompt_snapshot = self.prompt.assemble(sections)
        return self.prompt_snapshot

    def view(self, pruning=None, projection=None):
        end, prefix = projection or self.projection or (1, self.history[:1])
        # Anchors are positions in unmodified history. Neither summaries nor Dreaming
        # receive synthetic policy messages as if they came from the user.
        messages = [prefix[0], *self.memory.snapshot, *prefix[1:]]
        start = end
        overlays = self.memory.deltas + self.harness.deltas
        overlays.extend((self.harness.anchor, msg) for msg in self.harness.references())
        for boundary, message in sorted(overlays, key=lambda pair: pair[0]):
            stop = max(end, boundary)
            messages.extend((pruning or self.pruning).render(
                self.history[start:stop], self.record_ids[start:stop]))
            messages.append(message)
            start = stop
        messages.extend((pruning or self.pruning).render(self.history[start:], self.record_ids[start:]))
        return messages

    def _refresh(self, prompt):
        if self.memory.refresh(prompt, self.usage.budget, len(self.history),
                               self.harness.runtime("memory_tokens", 2400, 256, 4000)):
            self.harness.epoch += 1

    def _prune(self, incoming):
        if not any(not isinstance(m["content"], HookFeedback) for m in incoming):
            return self.pruning
        end = self.projection[0] if self.projection else 0
        messages, ids = self.history[end:], self.record_ids[end:]
        turns = []
        # Consecutive steering messages belong to the same model turn.
        for i, m in enumerate(messages):
            if m["role"] == "user" and not isinstance(m["content"], HookFeedback):
                if not i or messages[i-1]["role"] != "user" or isinstance(messages[i-1]["content"], HookFeedback):
                    turns.append(ids[i])
        turns.append(self.record_ids[-1] + 1)
        # Compare deadlines directly to avoid a rounding error exactly at expiry.
        expired = self.last_reply is not None and monotonic() >= self.last_reply + IDLE_SECONDS
        idle = IDLE_SECONDS if expired else 0
        return self.pruning.plan(messages, ids, turns, idle, self.artifact_records.values())

    def _plan(self, context=None):
        return (context or self.context).build([*self.workspace.schemas, SCHEMA, READ_SCHEMA, RESULT_SCHEMA])

    def _incoming(self):
        return [{"role": "user", "content": text} for text in self.pending]

    async def compact(self, mode="global", *, automatic=False, pruning=None):
        validate_groups(self.history)
        start, end, previous = 1, len(self.history), []
        if mode == "local":
            if self.projection:
                start, prefix = self.projection
                previous = prefix[1:]
            # A pending user starts the next turn. Otherwise leave the latest turn intact.
            if not (automatic and any(not isinstance(t, HookFeedback) for t in self.pending)):
                end = next((i for i in range(end - 1, start - 1, -1)
                            if self.history[i]["role"] == "user" and
                            not isinstance(self.history[i]["content"], HookFeedback)), start)
                if end == start and automatic:
                    # Long single turn: keep the last complete tool group in the live tail.
                    end = next((i for i in range(len(self.history)-1, start, -1)
                                if self.history[i].get("tool_calls")), start)
        if end <= start or not any(m["role"] == "user" or m.get("tool_calls")
                                   for m in self.history[start:end]):
            raise ValueError("没有可压缩的完整历史区段")
        first, through = self.record_ids[start], self.record_ids[end - 1]
        users = [u for u in self.transcript.users(through) if u["record"] >= first or mode == "global"]
        records = [{"record": rid, "source": "hook" if isinstance(m["content"], HookFeedback)
                    else m["role"], "message": m}
                   for rid, m in zip(self.record_ids[start:end], self.history[start:end])]
        data = await summarize(self.client, self.model, records, users, mode, self.usage)
        prompt = self._assemble_prompt(rebuild=mode == "global")
        system = {"role": "system", "content": prompt.text + "\n" + CONTINUE}
        handoff = {"from_record": first, "through_record": through, "handoff": data}
        refs = {key: rid for key, rid in self.artifact_records.items()
                if rid <= through and (mode == "global" or rid >= first)}
        if refs:
            handoff["artifact_records"] = refs
        protected = {rid: item for rid, item in self.recovery.protected.items()
                     if rid <= through and (mode == "global" or rid >= first)}
        if protected:
            handoff["protected_results"] = protected

        # Stage the replacement off to the side. No await between final budget check and commit.
        context = self.context.fresh()
        files = []
        if mode == "global":
            files = await self.recovery.restore(self.workspace, self.hooks)
        plan = self._plan(context=context)
        remaining = (pruning or self.pruning).after(through)
        incoming = self._incoming()
        ceiling = self.usage.budget.available
        if automatic:
            old_plan = self._plan()
            old_size = Breakdown.measure(self.view(pruning) + incoming, old_plan.schemas).total
            ceiling = min(ceiling, old_size - 1)
        while True:
            if files:
                handoff["recent_files"] = files
            else:
                handoff.pop("recent_files", None)
            summary = {"role": "assistant", "content": json.dumps(handoff, ensure_ascii=False)}
            prefix = [system, *previous, summary]
            candidate = ([system, *self.memory.replacement(), summary, *self.harness.references(rebuild=True)] if mode == "global"
                         else self.view(remaining, (end, prefix))) + incoming
            if Breakdown.measure(candidate, plan.schemas).total <= ceiling:
                break
            if not files:
                raise ValueError("交接记录超出预算或未节省空间，保留原上下文")
            files.pop()
        validate_groups(candidate)
        if mode == "local" and plan.deferred:
            context.restore(candidate)
        self.transcript.verify()
        rid = self.transcript.append(mode + "_summary", summary)
        self.pruning = remaining
        self.context = context
        if mode == "local":
            self.projection = (end, prefix)
            self.harness.epoch += 1
        else:
            self.memory.rebase()
            self.harness.consolidate(len(prefix))
            self.history = prefix
            self.record_ids = [self.record_ids[0], rid]
            self.projection = None
        self.compacted = True
        return Event("compacted", f"{mode} · 保留 {len(users)} 条用户原文 · {self.usage.last_report}")

    def _result(self, call, content, execution=None):
        self._append({"role": "tool", "tool_call_id": call["id"], "content": content}, execution=execution)
        if not isinstance(content, ToolFailure):
            self.recovery.remember(call, content, self.record_ids[-1])
        if content.startswith('{"artifact_id":'):
            try:
                key = json.loads(content).get("artifact_id")
            except ValueError:
                return
            if isinstance(key, str) and key in self.transcript.artifacts.entries:
                self.artifact_records.setdefault(key, self.record_ids[-1])

    def context_report(self):
        plan = self._plan()
        report = self.usage.report(Breakdown.measure(self.view(), plan.schemas))
        store = self.transcript.artifacts
        target = threshold(self.usage.budget, self.strategy)
        exposure = "Responses 搜索" if plan.native else "Chat 代理" if plan.deferred else "全量"
        return (report + "\n" + self.harness.report()
                + f"\n记忆修订 {self.memory.revision} · 记忆增量 {len(self.memory.deltas)} · 工具 {exposure}"
                + f"\n压缩策略 {self.strategy} · 自动触发线 {target or '关闭'}"
                f"\n已加载记忆 {len(self.memory.rows)} · 待审核 {len(self.memory.dream.proposals)}"
                f"\n外置结果 {len(store.entries)} 份 · {store.used:,} / {store.quota:,} B"
                f"\nL2 省略 {len(self.pruning.snipped)} 条记录 · L3 衰减 {len(self.pruning.decayed)} 条结果"
                f"\nPrompt sections {len(self.prompt_snapshot.sections)} · cache boundary {self.prompt_snapshot.cache_boundary}"
                f" · cache key {self.prompt_snapshot.cache_key[:12]}")

    async def run(self, prompt: str) -> AsyncIterator[Event]:
        args = prompt.split()
        command = args[0] if args else ""
        if command == "/learning":
            yield Event("context", self.learning.report())
            return
        if self.learning.running or self.evaluation.active:
            yield Event("error", "任务或经验整理正在进行，请稍后再试")
            return
        if command == "/skills":
            yield Event("context", self.harness.preview(" ".join(args[1:]), self.usage.budget.available))
            return
        if command in ("/rsi", "/trace"):
            try:
                if not self.evolution:
                    raise ValueError("启动时请指定 --rsi")
                handler = self.evolution.trace.command if command == "/trace" else self.evolution.command
                with self.learning.reserve(command):
                    result = await handler(args[1:])
                yield Event("context", result)
            except (OSError, ValueError, TypeError, KeyError, httpx.HTTPError, OpenAIError) as exc:
                detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                yield Event("error", f"RSI 操作失败：{detail}")
            return
        if command == "/eval":
            try:
                reply = self.evaluation.command(args[1:])
                if args[1:] in (["pass"], ["fail"], ["correction"]):
                    reply += self.learning.feedback(args[1])
                yield Event("context", reply)
            except (OSError, ValueError) as exc:
                yield Event("error", f"评估操作失败：{exc}")
            return
        managed = command in COMMANDS | {"/team", "/harness", "/compact", "/collapse", "/transcript"}
        if self.evolution:
            try:
                self.evolution.stage()
            except (OSError, ValueError, TypeError, KeyError) as exc:
                yield Event("warning", f"保留当前 RSI 版本：{type(exc).__name__}")
        turn = None if managed else Turn(self)
        self.evaluation.active = turn
        try:
            if turn:
                await self.hooks.emit(HookEvent(Phase.TURN_START, turn_id=turn.id))
            async with aclosing(self._run(prompt)) as events:
                async for event in events:
                    if turn and event.kind == "error":
                        turn.outcome = "error"
                    if turn and event.kind == "compacted":
                        turn.compactions += 1
                    yield event
            if turn and turn.outcome != "error":
                turn.outcome = "completed"
        except Exception as exc:
            if turn:
                turn.outcome = "error"
                turn.reason = failure_reason(exc)
                if isinstance(exc, httpx.HTTPError):
                    # 流已建立后 SDK 可能直接抛出传输异常，不能重放已输出的内容。
                    raise OpenAIError(f"模型连接中断 ({turn.reason})") from None
            raise
        finally:
            if turn:
                try:
                    await turn.end_step(self.hooks, turn.outcome)
                finally:
                    self.evaluation.finish(self)
                await self.hooks.emit(HookEvent(Phase.TURN_END, turn_id=turn.id,
                                                step=len(turn.steps), outcome=turn.outcome,
                                                reason=turn.reason or turn.outcome))
        if turn and self.learning.notice:
            yield Event("warning", self.learning.notice)

    async def _run(self, prompt):
        words = prompt.split(maxsplit=1)
        if words and words[0] == "/harness":
            try:
                if len(words) == 2:
                    if words[1] != "reload":
                        raise ValueError("用法 /harness 或 /harness reload")
                    self.harness.reload(len(self.history))
                yield Event("context", self.harness.report())
            except (OSError, ValueError) as exc:
                yield Event("error", f"Harness 未切换：{exc}")
            return
        if words and words[0] == "/team":
            if self.team is None:
                yield Event("context", "未启用团队协作，请使用 --team 指定配置文件")
                return
            try:
                yield Event("context", await self.team.command(prompt))
            except httpx.HTTPStatusError as exc:
                yield Event("error", f"协作请求被拒绝 HTTP {exc.response.status_code}")
            except (httpx.HTTPError, OSError, ValueError) as exc:
                yield Event("error", f"协作命令失败 ({type(exc).__name__})")
            return
        if words and words[0] in COMMANDS:
            try:
                result = await self.memory.command(self, prompt)
                self._refresh("")
                yield Event("context", result)
            except OpenAIError as exc:
                yield Event("error", f"Dreaming 请求失败：{type(exc).__name__}")
            except (OSError, ValueError, KeyError, TypeError) as exc:
                yield Event("error", f"记忆操作失败：{exc}")
            return
        try:
            self._refresh(prompt)
        except (OSError, ValueError, KeyError, TypeError):
            self.memory.rows = []
            self.memory.selected = []
            self.memory.rebase()
            self.harness.epoch += 1
            yield Event("warning", "本地记忆读取失败，本轮不加载记忆。")
        if prompt.strip() in ("/compact", "/collapse"):
            try:
                yield await self.compact("global" if prompt.strip() == "/compact" else "local")
            except OpenAIError as exc:
                yield Event("error", f"摘要请求失败，保留原上下文：{type(exc).__name__}")
            except (ValueError, OSError) as exc:
                yield Event("error", f"未切换上下文：{exc}")
            return
        if prompt.strip() == "/transcript":
            yield Event("context", str(self.transcript.path))
            return
        self.harness.choose(prompt, self.usage.budget.available, len(self.history))
        self.pending.append(prompt)
        stop_active = False
        recovering = recovered = paused = False
        turn = self.evaluation.active
        progress = Progress()
        for step in range(self.max_steps):
            await turn.start_step(self.hooks)
            incoming = self._incoming()
            if incoming:
                progress.history.clear()
                steering = [m["content"] for m in incoming if not isinstance(m["content"], HookFeedback)]
                if step and steering:
                    self.harness.choose("\n".join(steering), self.usage.budget.available, len(self.history))
            pruning = self._prune(incoming)
            plan = self._plan()
            messages = self.view(pruning) + incoming
            breakdown = Breakdown.measure(messages, plan.schemas)
            if pruning != self.pruning:
                # Only apply a smaller projection.
                original = self.view() + incoming
                baseline = Breakdown.measure(original, plan.schemas)
                if breakdown.total >= baseline.total:
                    pruning, messages, breakdown = self.pruning, original, baseline
            if pruning != self.pruning:
                try:
                    self.transcript.verify()
                except (ValueError, OSError) as exc:
                    self.pending.clear()
                    yield Event("error", f"无法验证历史备份，本次未发送，请重试：{exc}")
                    return
            budget = self.usage.budget
            target = threshold(budget, self.strategy)
            notice = None
            if (incoming and breakdown.total > budget.available
                    and Breakdown.measure([self.history[0], *incoming], []).total > budget.available):
                self.pending.clear()
                turn.reason = "input_budget"
                yield Event("error", "新输入本身已超出预算，本次未发送，请缩短后重发。")
                return
            if recovering or (not paused and target is not None and breakdown.total >= target
                              and len(self.history) > 1):
                mode = "global" if recovering or self.strategy == "summary" else "local"
                try:
                    notice = await self.compact(mode, automatic=True, pruning=pruning)
                    pruning = self.pruning
                except (OpenAIError, ValueError, OSError) as exc:
                    reason = type(exc).__name__ if isinstance(exc, OpenAIError) else str(exc)
                    notice = Event("warning", f"自动压缩未切换：{reason}")
                    paused = True
                    if recovering:
                        self.pending.clear()
                        turn.reason = "recovery_failed"
                        yield Event("error", f"全量恢复失败：{reason}。已停止，未入历史的追加输入请重发。")
                        return
                # Steering received during the summary must be included exactly once.
                incoming = self._incoming()
                plan = self._plan()
                messages = self.view(pruning) + incoming
                breakdown = Breakdown.measure(messages, plan.schemas)
                if mode == "global":
                    recovered = True
                recovering = False
                paused = paused or breakdown.total >= target
                if (mode == "local" and breakdown.total > budget.available
                        and not recovered and step + 1 < self.max_steps):
                    turn.steps[-1]["recovery"] = "local_overflow"
                    yield notice
                    recovering = True
                    continue
            if breakdown.total > budget.available:
                self.pending.clear()
                if notice:
                    yield notice
                turn.reason = "input_budget"
                yield Event("error", f"输入估算 {breakdown.total:,} 超出预算 {budget.available:,}。"
                            "本次未发送，未加入的新输入请缩短后重发。可用 /context 查看已有历史。")
                return
            signature = digest(plan.schemas)
            if pruning != self.pruning or self.tool_digest not in (None, signature):
                self.harness.epoch += 1
            self.tool_digest = signature
            for message in incoming:
                self._append(message, "hook" if isinstance(message["content"], HookFeedback) else "user")
            self.pending.clear()
            self.pruning = pruning
            if notice:
                yield notice
            if breakdown.total >= budget.available * 0.8:
                yield Event("warning", f"输入预算已用约 {breakdown.total/budget.available:.1%}，建议缩小任务范围。")
            self.usage.observe_prefix(messages, signature)
            try:
                stream = await open_stream(self, messages, plan, breakdown)
            except BadRequestError as exc:
                if not overflow(exc) or self.strategy == "manual":
                    raise
                if recovered or step + 1 >= self.max_steps:
                    turn.reason = "context_overflow"
                    yield Event("error", "服务端上下文超限，已停止重试。")
                    return
                recovering = True
                turn.steps[-1]["recovery"] = "server_overflow"
                yield Event("warning", "服务端上下文超限，尝试一次全量恢复。")
                continue
            text, parts, finish = [], {}, None
            usage = None
            async with stream:
                async for chunk in stream:
                    if plan.native:
                        if chunk.type == "response.output_text.delta":
                            text.append(chunk.delta)
                            yield Event("delta", chunk.delta)
                        elif chunk.type == "response.completed" and chunk.response.status == "completed":
                            usage = responses.completed(chunk.response, parts)
                            finish = "tool_calls" if parts else "stop"
                        continue
                    if chunk.usage is not None:
                        usage = chunk.usage
                    if not chunk.choices:
                        continue
                    choice = chunk.choices[0]
                    finish = choice.finish_reason or finish
                    if choice.delta.content:
                        text.append(choice.delta.content)
                        yield Event("delta", choice.delta.content)
                    for delta in choice.delta.tool_calls or []:
                        call = parts.setdefault(delta.index, {
                            "type": "function", "id": "",
                            "function": {"name": "", "arguments": ""},
                        })
                        call["id"] = delta.id or call["id"]
                        if delta.function:
                            call["function"]["name"] += delta.function.name or ""
                            call["function"]["arguments"] += delta.function.arguments or ""

            yield Event("usage", self.usage.finish(usage))
            calls = [parts[i] for i in sorted(parts)]
            if finish not in ("stop", "tool_calls") or not (calls or text) or (finish == "tool_calls" and not calls):
                turn.reason = "incomplete_response"
                yield Event("error", f"响应未完成 ({finish})，未执行本轮工具。")
                return
            if any(not c["id"] or not c["function"]["name"] for c in calls):
                turn.reason = "invalid_call"
                yield Event("error", "工具调用缺少 ID 或名称")
                return
            if len({c["id"] for c in calls}) != len(calls):
                turn.reason = "invalid_call"
                yield Event("error", "工具调用 ID 重复，未执行本轮工具。")
                return
            message = {"role": "assistant", "content": "".join(text)}
            if calls:
                message["tool_calls"] = calls
            self._append(message)
            turn.steps[-1]["calls"] = len(calls)
            if not calls and not self.pending:
                try:
                    reason = await self.hooks.emit(HookEvent(
                        Phase.STOP, content=message["content"], stop_active=stop_active,
                        turn_id=turn.id, step=step+1))
                except ValueError as exc:
                    yield Event("error", str(exc))
                    return
                if self.pending:
                    continue
                if not reason:
                    return
                if stop_active:
                    turn.reason = "stop_rejected"
                    yield Event("error", "Stop Hook 复查仍未通过，已停止自动重试。")
                    return
                if step + 1 == self.max_steps:
                    break
                stop_active = True
                self.pending.append(HookFeedback(f"[Stop hook] {reason}"))
                yield Event("continuation", reason)
                continue

            # Every accepted call ID must have a result, even after cancellation.
            results = {}
            dispatched = {}
            try:
                for batch in batches(calls, self.harness.runtime("parallel_reads", 4, 1, 8)):
                    # Give queued control commands a chance before starting more work.
                    await asyncio.sleep(0)
                    if self.pending:
                        break
                    for call in batch:
                        yield Event("tool", call["function"]["name"])
                    if self.pending:
                        break
                    for call in batch:
                        dispatched[call["id"]] = len(dispatched) + 1
                    await execute_batch(self.workspace, batch, results, self.hooks, self.pending,
                                        visible=plan.visible, search=self.context.search,
                                        transcript=self.transcript, memory=self.memory, turn_id=turn.id, step=step+1)
                    for call in batch:
                        if call["id"] in results:
                            yield Event("result", results[call["id"]])
            finally:
                # results 按异步任务实际返回顺序插入，消息仍按原调用顺序写入。
                completed = {key: i for i, key in enumerate(results, 1)}
                for call in calls:
                    key = call["id"]
                    content = results.get(key, ToolFailure("Cancelled by user. Verify state before replanning."))
                    state = "success"
                    if key not in results:
                        state = "cancelled"
                    elif isinstance(content, ToolFailure):
                        state = "blocked" if content.startswith(("Blocked by", "Denied by", "Error: tool not exposed",
                                                                 "Error: Direct MCP")) else "failed"
                    self._result(call, content, dict(dispatch=dispatched.get(key), completion=completed.get(key),
                                                     state=state))
            if len(results) < len(calls):
                yield Event("cancelled", str(len(calls) - len(results)))
            elif calls and not self.pending:
                period = progress.repeated(calls, results, self.transcript.artifacts.entries)
                if period:
                    turn.reason = "no_progress"
                    turn.steps[-1]["period"] = period
                    yield Event("error", f"连续 3 次重复相同的 {period} 步工具操作和结果，已停止。请检查当前状态或调整任务。")
                    return
        turn.reason = "step_limit"
        yield Event("error", f"达到 {self.max_steps} 步执行上限，已停止。")
