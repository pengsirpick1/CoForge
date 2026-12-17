"""Local administration of the hub ACL. Run only on the trusted server host."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets

from . import identifier
from .server import load, save


def manage(acl, project, action, user, *, mentee=None, output=None,
           workspace=None, url="http://127.0.0.1:8765"):
    identifier(project)
    identifier(user)
    data = load(acl, {})
    members = data.setdefault(project, {})
    if action == "add":
        if user in members:
            raise ValueError("成员已存在")
        if output is None or not workspace or output.resolve() == acl.resolve():
            raise ValueError("请指定个人配置文件及客户端工作区")
        token = secrets.token_urlsafe(32)
        profile = dict(user=user, project=project, workspace=str(workspace), token=token, url=url)
        output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(profile, f, ensure_ascii=False, indent=2)
        members[user] = {"sha256": hashlib.sha256(token.encode()).hexdigest(), "mentees": []}
    elif user not in members:
        raise ValueError("成员不存在")
    elif action in ("publisher", "unpublisher", "platform_admin", "unplatform_admin"):
        members[user][action.removeprefix("un")] = not action.startswith("un")
    elif action == "remove":
        del members[user]
        for member in members.values():
            member["mentees"] = [u for u in member.get("mentees", []) if u != user]
    elif action in ("grant", "revoke"):
        if mentee not in members or user == mentee:
            raise ValueError("需要同项目中另一位已注册成员")
        targets = set(members[user].get("mentees", []))
        if action == "grant":
            targets.add(mentee)
        else:
            targets.discard(mentee)
        members[user]["mentees"] = sorted(targets)
    else:
        raise ValueError("未知操作")
    save(acl, data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="CoForge 协作服务本机权限管理")
    parser.add_argument("--acl", required=True, type=Path)
    parser.add_argument("--project", required=True)
    parser.add_argument("action", choices=("add", "grant", "revoke", "remove", "publisher", "unpublisher", "platform_admin", "unplatform_admin"))
    parser.add_argument("user")
    parser.add_argument("--mentee")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--workspace", help="客户端工作区绝对路径")
    parser.add_argument("--url", default="http://127.0.0.1:8765")
    args = parser.parse_args()
    try:
        manage(**vars(args))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print("已更新权限。请妥善保管个人配置，不要提交到仓库。")
