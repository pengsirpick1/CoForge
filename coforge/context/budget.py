"""Request estimates and provider usage are deliberately tracked separately."""
from dataclasses import dataclass, field
import json
from math import ceil
from hashlib import sha256
from time import monotonic


@dataclass(frozen=True)
class Budget:
    window: int
    output: int = 8192
    margin: int = 4096

    def __post_init__(self):
        if self.output <= 0 or self.margin < 0 or self.available <= 0:
            raise ValueError("输出上限须为正，安全余量非负，二者之和须小于上下文窗口")

    @property
    def available(self):
        return self.window - self.output - self.margin

    @classmethod
    def for_model(cls, model, window=None, output=8192, margin=4096):
        # Conservative decimal interpretation of DeepSeek's advertised 1M window.
        known = model in {"deepseek-v4-pro", "deepseek-flash", "deepseek-v4-flash"}
        if known and output > 393216:
            raise ValueError("DeepSeek 输出上限不能超过 393216")
        if window is None:
            window = 1_000_000 if known else 128_000
        return cls(window, output, margin)


def estimate(value):
    """Approximate compact JSON size. Not a provider tokenizer."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    byte_count = len(text.encode("utf-8"))
    # About 3 ASCII chars or one CJK character per token.
    return ceil(byte_count / 3), byte_count


@dataclass
class Breakdown:
    tokens: dict[str, int] = field(default_factory=dict)
    sizes: dict[str, int] = field(default_factory=dict)

    def add(self, label, value):
        tokens, size = estimate(value)
        self.tokens[label] = self.tokens.get(label, 0) + tokens
        self.sizes[label] = self.sizes.get(label, 0) + size

    @property
    def total(self):
        return sum(self.tokens.values())

    @classmethod
    def measure(cls, messages, tools):
        result = cls()
        labels = {"system": "系统", "user": "用户及追加指令", "assistant": "模型回复", "tool": "工具结果"}
        for message in messages:
            if "tool_calls" in message:
                result.add("工具调用", message["tool_calls"])
                message = {k: v for k, v in message.items() if k != "tool_calls"}
            result.add(labels[message["role"]], message)
        result.add("工具定义", tools)
        return result


class UsageMonitor:
    def __init__(self, budget):
        self.budget = budget
        self.requests = self.reported = 0
        self.inputs = self.outputs = 0
        self.hits = self.cache_inputs = self.misses = 0
        self.last = None
        self.last_report = ""
        self.previous = ()
        self.prefix_report = "尚无主循环请求"

    def observe_prefix(self, messages, tools_digest):
        # Compare exact ordered JSON of whole messages; these are not provider tokens.
        current = (tools_digest, *(sha256(json.dumps(
            m, ensure_ascii=False, separators=(",", ":")).encode()).digest() for m in messages))
        if self.previous:
            shared = 0
            for old, new in zip(self.previous, current):
                if old != new:
                    break
                shared += 1
            self.prefix_report = (f"工具声明一致 · 连续相同消息 {shared-1}/{len(self.previous)-1}"
                                  if shared else "工具声明变化")
        else:
            self.prefix_report = "首次主循环请求"
        self.previous = current

    def begin(self, breakdown):
        self.last = breakdown
        self.requests += 1
        self.started = monotonic()
        self.last_report = "尚未收到用量"

    def finish(self, usage):
        elapsed = monotonic() - self.started
        prefix = f"第 {self.requests} 次 · {elapsed:.1f}s · "
        prompt = getattr(usage, "prompt_tokens", None)
        completion = getattr(usage, "completion_tokens", None)
        if prompt is None or completion is None:
            self.last_report = prefix + "服务端用量未知"
            return self.last_report
        self.reported += 1
        self.inputs += prompt
        self.outputs += completion
        hits = getattr(usage, "prompt_cache_hit_tokens", None)
        if hits is None:
            hits = getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", None)
        if hits is not None:
            self.hits += hits
            self.cache_inputs += prompt
            misses = getattr(usage, "prompt_cache_miss_tokens", None)
            self.misses += (prompt - hits) if misses is None else misses
        cache = f"{hits:,}" if hits is not None else "未知"
        self.last_report = (prefix + f"输入 {prompt:,} · 输出 {completion:,} · 缓存命中 {cache}"
                            f" · 已知累计 {self.inputs + self.outputs:,}")
        return self.last_report

    def report(self, current):
        b = self.budget
        lines = [f"窗口 {b.window:,} · 输出预留 {b.output:,} · 安全余量 {b.margin:,}",
                 f"当前输入估算 {current.total:,} / {b.available:,} ({current.total/b.available:.1%})"]
        lines.append("本地前缀对比 · " + self.prefix_report)
        for label, count in current.tokens.items():
            lines.append(f"  {label}  ≈ {count:,} tokens  ({current.sizes[label]:,} B)")
        if self.last:
            lines.append(f"上次输入估算 {self.last.total:,} · {self.last_report}")
        if not self.reported:
            lines.append(f"已上报 0/{self.requests} 次 · 暂无服务端统计")
            return "\n".join(lines)
        rate = f"{self.hits/self.cache_inputs:.1%}" if self.cache_inputs else "未知"
        lines.append(f"已上报 {self.reported}/{self.requests} 次 · 输入 {self.inputs:,} · 输出 {self.outputs:,}"
                     f" · 总计 {self.inputs + self.outputs:,} · 已上报缓存命中率 {rate}")
        if self.cache_inputs:
            lines.append(f"缓存命中 {self.hits:,} · 未命中 {self.misses:,}")
        return "\n".join(lines)
