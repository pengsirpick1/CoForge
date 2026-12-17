"""Local, versioned memory. The revision file is also the audit record."""
from datetime import datetime, timezone
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from uuid import uuid4

SCOPES = ("session", "user", "project")
SECRET = re.compile(r"(?i)(?:sk-[\w-]{12,}|gh[pousr]_\w{12,}|github_pat_\w+|"
                    r"-----BEGIN [\w ]*PRIVATE KEY|(?:password|api[_-]?key|token|secret)"
                    r"""["']?\s*[:=]\s*["']?\S{5,}|bearer\s+\S{8,})""")


def digest(text):
    # Keep nested session paths below legacy Windows path limits.
    return hashlib.sha256(text.encode()).hexdigest()[:24]


def validate(scope, key, base, text, reason):
    if scope not in SCOPES or not isinstance(key, str) or not re.fullmatch(r"[\w.-]{1,64}", key):
        raise ValueError("范围应为 session/user/project，键名限 1–64 个字母、汉字、数字、点、横线或下划线")
    if type(base) is not int or base < 0:
        raise ValueError("需要非负的基准版本号")
    if SECRET.search(key):
        raise ValueError("疑似凭据，拒绝保存")
    for value, limit in ((reason, 500), (text, 2000)):
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise ValueError("正文与原因均不能为空，正文最多 2000 字符，原因最多 500 字符")
        if SECRET.search(value):
            raise ValueError("疑似凭据，拒绝保存")


class MemoryStore:
    def __init__(self, workspace, transcript, *, root=None, actor=None):
        session = transcript.path.parent
        self.session = session.name
        self.actor = actor or getpass.getuser()
        self.read_only = workspace.read_only
        base = Path(root) if root else session.parent.parent / "memory"
        self.project = digest(os.path.normcase(str(workspace.root)))
        self.dirs = {"session": session / "memory", "user": base / "users" / digest(self.actor),
                     "project": base / "projects" / self.project}

    def folder(self, scope, key):
        validate(scope, key, 0, "check", "check")
        return self.dirs[scope] / digest(key)

    def history(self, scope, key):
        return [json.loads(p.read_text(encoding="utf-8"))
                for p in sorted(self.folder(scope, key).glob("*.json"))]

    def entries(self, scope=None, *, deleted=False):
        if scope is not None and scope not in SCOPES:
            raise ValueError("未知记忆范围")
        rows = []
        for name in (scope,) if scope else SCOPES:
            for directory in self.dirs[name].glob("*"):
                latest = max(directory.glob("*.json"), default=None)
                if latest is None:
                    continue
                row = json.loads(latest.read_text(encoding="utf-8"))
                if deleted or row["text"] is not None:
                    rows.append(row)
        return sorted(rows, key=lambda r: r["updated_at"], reverse=True)

    def commit(self, scope, key, base, text, reason, *, source="manual", evidence=(), model=None,
               remote=None, merge_parent=None):
        if self.read_only:
            raise ValueError("只读会话禁止修改记忆")
        validate(scope, key, base, text if text is not None else "delete", reason)
        if source not in ("manual", "dreaming", "rsi", "rollback", "merge"):
            raise ValueError("未知修改来源")
        if source in ("dreaming", "rsi") and not evidence:
            raise ValueError("自动修订必须提供依据")
        folder = self.folder(scope, key)
        previous = self.history(scope, key)
        old = previous[-1] if previous else None
        if (old["version"] if old else 0) != base:
            raise ValueError("版本冲突，请查看最新记忆后重新决定")
        if (old["text"] if old else None) == text and remote is None and source != "merge":
            raise ValueError("记忆没有变化")
        now = datetime.now(timezone.utc).isoformat()
        row = dict(scope=scope, key=key, version=base+1, base=base, text=text, reason=reason,
                   created_at=old["created_at"] if old else now,
                   creator=old["creator"] if old else self.actor, updated_at=now, actor=self.actor,
                   source=source, session=self.session, project=self.project,
                   evidence=list(evidence), model=model)
        parent = old.get("id") if old else None
        row.update(id=uuid4().hex, parent=merge_parent or parent)
        if remote is not None:
            if remote["parent"] != parent:
                raise ValueError("远端记忆基线不匹配")
            row.update({k: remote[k] for k in ("id", "actor", "updated_at", "session")})
            row["replica"] = True
            if not old:
                row.update(creator=row["actor"], created_at=row["updated_at"])
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Publish the complete revision only if no other writer won this version.
        raw = json.dumps(row, ensure_ascii=False, indent=2).encode()
        fd, name = tempfile.mkstemp(dir=folder)
        temp = Path(name)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            destination = folder / f"{base+1:012}.json"
            if os.name == "nt":
                os.rename(temp, destination)  # Windows rename never replaces a destination.
            else:
                os.link(temp, destination)
        except FileExistsError:
            raise ValueError("版本冲突，请查看最新记忆后重新决定") from None
        finally:
            temp.unlink(missing_ok=True)
        return row
