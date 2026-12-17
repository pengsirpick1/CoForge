"""Single-process, filesystem-backed collaboration service."""
import argparse
import hashlib
import hmac
import json
import os
import re
from pathlib import Path
import tempfile
from threading import Lock
import time
from datetime import datetime, timezone

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import TTL, identifier, revision, safe_path
from ..memory.store import digest, SECRET


def load(path, default):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else default


def save(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


class Hub:
    def __init__(self, root, acl, clock=time.time):
        self.root, self.acl, self.clock = Path(root), Path(acl), clock
        self.lock = Lock()
        self.active = {}

    def dispatch(self, project, user, action, auth, body):
        with self.lock:
            acl = load(self.acl, {})
            members = acl.get(identifier(project), {})
            member = members.get(identifier(user))
            if not member or not auth.startswith("Bearer ") or len(auth) < 39:
                raise PermissionError
            hashed = hashlib.sha256(auth[7:].encode()).hexdigest()
            if not hmac.compare_digest(member["sha256"], hashed):
                raise PermissionError
            folder = self.root / digest(project)
            if action == "rsi":
                from ..evolution.hub import dispatch
                return dispatch(self.root, project, user, member, acl, body)
            if action == "activity":
                now = self.clock()
                sid = identifier(body["session"])
                changes = body["changes"]
                if not isinstance(changes, list) or len(changes) > 200:
                    raise ValueError
                active = {k: t for k, t in self.active.get(project, {}).items()
                          if now - t < TTL and k[0] in members}
                for path in changes:
                    if not safe_path(path):
                        raise ValueError
                    active[user, sid, path] = now
                self.active[project] = active
                return [{"user": who, "session": session, "path": path, "age": int(now - t)}
                        for (who, session, path), t in active.items()]
            if action == "memory":
                return self.sync(folder, user, body)
            if action == "archive":
                return self.archive(folder, user, body)
            if action == "review":
                owner = identifier(body.get("owner", user))
                if owner not in members or (owner != user and
                        (not isinstance(member.get("mentees"), list) or owner not in member["mentees"])):
                    raise PermissionError
                home = folder / "sessions" / digest(owner)
                if "session" not in body:
                    return [p.stem for p in sorted(home.glob("*.json"), key=os.path.getmtime, reverse=True)]
                sid = identifier(body["session"])
                if not re.fullmatch("[a-f0-9]{32}", sid):
                    raise ValueError
                data = load(home / (sid + ".json"), {"records": []})
                start = body.get("offset", 0)
                if type(start) is not int or start < 0:
                    raise ValueError
                view = {"total": len(data["records"]), "records": data["records"][start:start+20]}
                if owner == user:
                    view["session_memory"] = data.get("memory", [])
                return view
            raise ValueError

    def sync(self, folder, user, body):
        path = folder / "memory.json"
        data = load(path, {})
        updates = body["updates"]
        if not isinstance(updates, list) or len(updates) > 100:
            raise ValueError
        changed = False
        for item in updates:
            row = revision(item)
            bucket = "project" if row["scope"] == "project" else "user/" + user
            chain = data.setdefault(bucket, {}).setdefault(row["key"], [])
            if any(r["id"] == row["id"] for r in chain):
                continue
            if row["parent"] != (chain[-1]["id"] if chain else None):
                continue  # Return canonical history for client-side conflict resolution.
            chain.append(dict(row, actor=user, updated_at=datetime.now(timezone.utc).isoformat()))
            changed = True
        if changed:
            save(path, data)
        known = set(body.get("known", []))
        return [[{k: chain[-1][k] for k in ("scope", "key", "id")}] if chain[-1]["id"] in known else chain
                for bucket in ("project", "user/" + user)
                for chain in data.get(bucket, {}).values() if chain]

    @staticmethod
    def archive(folder, user, body):
        sid = identifier(body["session"])
        if not re.fullmatch("[a-f0-9]{32}", sid):
            raise ValueError
        path = folder / "sessions" / digest(user) / (sid + ".json")
        data = load(path, {"records": []})
        records = body["records"]
        if not isinstance(records, list) or len(records) > 50 or not isinstance(body["memory"], list):
            raise ValueError
        if SECRET.search(json.dumps(body, ensure_ascii=False)):
            raise ValueError
        if body["offset"] == len(data["records"]):
            data["records"].extend(records)
            data["memory"] = body["memory"]
            save(path, data)
        return len(data["records"])


def create_app(root, acl, **kwargs):
    hub = Hub(root, acl, **kwargs)

    async def route(request):
        try:
            raw = bytearray()
            async for part in request.stream():
                raw.extend(part)
                if len(raw) > 2_000_000:
                    return JSONResponse({}, 413)
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError
            result = await run_in_threadpool(hub.dispatch, **request.path_params,
                                             auth=request.headers.get("authorization", ""), body=body)
            return JSONResponse(result)
        except PermissionError:
            return JSONResponse({"error": "forbidden"}, 403)
        except (ValueError, TypeError, KeyError, AttributeError, BlockingIOError):
            return JSONResponse({"error": "invalid request"}, 400)

    return Starlette(routes=[Route("/v1/{project}/{user}/{action}", route, methods=["POST"])])


if __name__ == "__main__":
    import uvicorn
    parser = argparse.ArgumentParser()
    parser.add_argument("--acl", type=Path, required=True)
    parser.add_argument("--data", type=Path, default=Path.home() / ".coforge" / "hub")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    uvicorn.run(create_app(args.data, args.acl), host="127.0.0.1", port=args.port, access_log=False)
