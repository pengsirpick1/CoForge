"""从当前会话读取片段，不打开 artifact，不推测历史完成顺序。"""
import json
import re

from ..memory.store import SECRET


def clip(text):
    if SECRET.search(text) or re.search(r"[\w.+-]+@[\w.-]+\.\w+|(?:[A-Z]:\\Users\\|/home/)", text, re.I):
        return "[redacted]"
    if text.startswith('{"artifact_id":'):
        return "[artifact omitted]"
    return text[:600] + (" [truncated]" if len(text) > 600 else "")


def fragment(agent, number, span=None):
    ledger = agent.evaluation
    index = int(number) - ledger.count + len(ledger.recent) - 1
    if not 0 <= index < len(ledger.recent):
        raise ValueError("请选择本会话最近十轮之一")
    turn = ledger.recent[index]
    start, end = turn["first"], turn["last"]
    if span:
        a, _, b = span.partition("-")
        start, end = int(a), int(b or a)
    if not turn["first"] <= start <= end <= turn["last"] or end - start >= 32:
        raise ValueError("请选择本轮内 1–32 条记录")
    transcript = agent.transcript
    transcript.verify()
    events, pending = [], {}
    with transcript.path.open("rb") as file:
        file.seek(transcript.offsets[start - 1])
        for rid in range(start, end + 1):
            row = json.loads(file.readline())
            if row["id"] != rid:
                raise ValueError("记录编号不一致")
            role = row["source"]
            if role not in ("user", "assistant", "tool"):
                continue
            msg = row["message"]
            event = dict(record=rid, role=role, content=clip(msg.get("content") or ""))
            if role == "assistant" and msg.get("tool_calls"):
                event["calls"] = []
                for call in msg["tool_calls"]:
                    fn = call["function"]
                    item = dict(id=clip(call["id"]), name=clip(fn["name"]),
                                arguments=clip(fn["arguments"]), result="missing")
                    pending[call["id"]] = item
                    event["calls"].append(item)
            elif role == "tool":
                key = msg["tool_call_id"]
                call = pending.pop(key, None)
                event.update(call_id=clip(key), paired=call is not None,
                             execution=row.get("execution", dict(state=row.get("status", "unknown"),
                                                                  dispatch=None, completion=None)))
                if call:
                    call["result"] = rid
            events.append(event)
    feedback = None
    with ledger.path.open(encoding="utf8") as file:
        for line in file:
            row = json.loads(line)
            if row["kind"] == "feedback" and row["turn"] == turn["id"]:
                if row["label"] in ("pass", "fail", "correction"):
                    feedback = row["label"]
    return dict(turn=turn["id"], feedback=feedback, events=events)


def validate_selection(data):
    events = data["events"]
    if not events or not any(e["role"] == "user" and e["content"] not in ("", "[redacted]") for e in events):
        raise ValueError("需要包含可用用户证据")
    if any(not e.get("paired", True) or any(c["result"] == "missing" for c in e.get("calls", []))
           for e in events):
        raise ValueError("缺少配对调用或结果，请重新选择")
    if len(json.dumps(data, ensure_ascii=False)) > 12000:
        raise ValueError("超出 12000 字符预算，请缩小范围")
