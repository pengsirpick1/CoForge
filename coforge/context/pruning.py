"""Reversible request views keyed by immutable transcript record IDs."""
from dataclasses import dataclass, field
import hashlib
import json

from .budget import estimate
from ..tools import ToolFailure

KEEP_TURNS = 6
MIN_SAVINGS = 2000
IDLE_SECONDS = 3600
KEEP_RESULTS = 5
EXPLORATION = {"read", "glob", "grep"}


@dataclass
class Pruning:
    # First record of each contiguous range carries the boundary.
    snipped: dict[int, dict | None] = field(default_factory=dict)
    decayed: dict[int, dict] = field(default_factory=dict)

    def render(self, messages, ids):
        out = []
        for rid, msg in zip(ids, messages, strict=True):
            replacement = self.snipped.get(rid, self.decayed.get(rid, msg))
            if replacement is not None:
                out.append(replacement)
        return out

    def after(self, through):
        return Pruning({k: v for k, v in self.snipped.items() if k > through},
                       {k: v for k, v in self.decayed.items() if k > through})

    def plan(self, messages, ids, turns, idle, artifacts):
        if len(turns) <= KEEP_TURNS and idle < IDLE_SECONDS:
            return self
        cutoff = turns[-KEEP_TURNS] if len(turns) > KEEP_TURNS else 0
        groups = list(explorations(messages, ids, set(artifacts) | recalled(messages)))
        old = [(i, end) for i, end in groups if ids[end-1] < cutoff and ids[i] not in self.snipped]
        snips = {}
        savings = 0
        for start, end in ranges(old, ids):
            names = sorted({c["function"]["name"] for m in messages[start:end]
                            for c in m.get("tool_calls", [])})
            boundary = {"role": "assistant", "content": (
                f"[Snip: exploratory {', '.join(names)} omitted, transcript records "
                f"{ids[start]}-{ids[end-1]}. Recover originals with read_transcript(record).]")}
            current = self.render(messages[start:end], ids[start:end])
            gain = estimate(current)[0] - estimate([boundary])[0]
            if gain > 0:
                snips.update(dict.fromkeys(ids[start:end]))
                snips[ids[start]] = boundary
                savings += gain
        result = self.after(0)
        if savings >= MIN_SAVINGS:
            result.snipped.update(snips)
            for rid in snips:
                result.decayed.pop(rid, None)
        if idle >= IDLE_SECONDS:
            results = [j for i, end in groups if ids[i] not in result.snipped
                       for j in range(i+1, end) if ids[j] not in result.decayed]
            for j in results[:-KEEP_RESULTS]:
                rid, msg = ids[j], messages[j]
                digest = hashlib.sha256(msg["content"].encode()).hexdigest()
                note = (f"[Old output SHA-256 {digest}. Original: read_transcript(record={rid}). "
                        "Repeat the matching call for current data, which may differ.]")
                if estimate(note)[0] < estimate(msg["content"])[0]:
                    result.decayed[rid] = {**msg, "content": note}
        return result


def recalled(messages):
    records = set()
    for message in messages:
        for call in message.get("tool_calls", []):
            fn = call["function"]
            if fn["name"] == "read_transcript":
                try:
                    args = json.loads(fn["arguments"])
                except (ValueError, TypeError):
                    continue
                if isinstance(args, dict) and type(args.get("record")) is int:
                    records.add(args["record"])
    return records


def explorations(messages, ids, protected):
    for i, msg in enumerate(messages):
        calls = msg.get("tool_calls")
        if not calls or msg["role"] != "assistant" or msg.get("content"):
            continue
        end = i + 1 + len(calls)
        if end > len(messages) or protected.intersection(ids[i:end]):
            continue
        if end < len(messages) and messages[end]["role"] == "tool":
            continue
        if all(c["function"]["name"] in EXPLORATION and r["role"] == "tool"
               and r.get("tool_call_id") == c["id"] and not isinstance(r["content"], ToolFailure)
               for c, r in zip(calls, messages[i+1:end])):
            yield i, end


def ranges(groups, ids):
    start = end = None
    for i, stop in groups:
        if start is not None and (end != i or ids[i] != ids[i-1] + 1):
            yield start, end
            start = None
        if start is None:
            start = i
        end = stop
    if start is not None:
        yield start, end
