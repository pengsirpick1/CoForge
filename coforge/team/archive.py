"""Project session backups. Keep the original transcript and tool output local."""
import asyncio
import json

from ..memory.store import SECRET
from . import safe_path


def public_record(row):
    msg = row["message"]
    item = {"record": row["id"], "time": row["time"], "source": row["source"]}
    if row["source"] in ("user", "assistant"):
        item["text"] = (msg.get("content") or "")[:8000]
        for c in msg.get("tool_calls", []):
            fn = c["function"]
            event = {"tool": fn["name"], "id": c["id"]}
            if fn["name"] in ("write", "edit"):
                try:
                    args = json.loads(fn["arguments"])
                    if isinstance(args, dict) and safe_path(args.get("path")):
                        event["proposed"] = {k: args[k][:4000] for k in ("path", "content", "old", "new")
                                             if isinstance(args.get(k), str)}
                except (ValueError, TypeError):
                    pass
            item.setdefault("calls", []).append(event)
    elif row["source"] == "tool":
        item["id"] = msg.get("tool_call_id")
        item["status"] = row.get("status", "returned")
    raw = json.dumps(item, ensure_ascii=False)
    if SECRET.search(raw) or len(raw.encode()) > 60_000:
        return {"record": row["id"], "source": row["source"], "redacted": True}
    return item


def batch(folder):
    log = folder / "transcript.jsonl"
    state = folder / "archive.cursor"
    try:
        offset, position, count = map(int, state.read_text().split())
    except (FileNotFoundError, ValueError):
        offset = position = count = 0
    files = list((folder / "memory").glob("*/*.json"))
    if log.stat().st_size == position and len(files) == count:
        return None
    records = []
    with log.open("rb") as f:
        f.seek(position)
        for _ in range(20):
            line = f.readline()
            if not line.endswith(b"\n"):
                break
            records.append(public_record(json.loads(line)))
            position = f.tell()
    memory = [json.loads(p.read_text(encoding="utf-8")) for p in files]
    return ({"session": folder.name, "offset": offset, "records": records, "memory": memory},
            f"{offset + len(records)} {position} {len(files)}")


async def sync_archives(sessions, post):
    for folder in sessions.iterdir():
        if not (folder / "transcript.jsonl").is_file():
            continue
        packet = await asyncio.to_thread(batch, folder)
        if packet is None:
            continue
        payload, cursor = packet
        ack = await post("archive", payload)
        if ack == payload["offset"] + len(payload["records"]):
            (folder / "archive.cursor").write_text(cursor)
        elif type(ack) is int and ack >= 0:
            # Another process may have uploaded this session or an ACK was lost.
            with (folder / "transcript.jsonl").open("rb") as f:
                for _ in range(ack):
                    if not f.readline():
                        raise ValueError("Invalid archive cursor")
                (folder / "archive.cursor").write_text(f"{ack} {f.tell()} -1")
