"""Non-blocking team client. Coding and memory commits remain local."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
from time import monotonic

import httpx

from . import TTL, identifier, safe_path
from .archive import sync_archives
from .replica import Replica
from ..hooks import Phase
from ..memory.store import digest


class TeamConfig:
    def __init__(self, config, workspace_root, home=None):
        self.user = identifier(config["user"])
        self.project = identifier(config["project"])
        self.token = config["token"]
        if not isinstance(self.token, str) or len(self.token) < 32 or not self.token.isascii():
            raise ValueError("团队令牌至少需要 32 个 ASCII 字符")
        url = httpx.URL(config["url"])
        if (not url.host or url.userinfo or url.query or url.fragment or
                not (url.scheme == "https" or (url.scheme == "http" and
                     url.host in ("localhost", "127.0.0.1", "::1")))):
            raise ValueError("团队服务要求 HTTPS，本机回环地址可使用 HTTP")
        path = Path(config["workspace"])
        if not path.is_absolute() or path.resolve() != workspace_root.resolve():
            raise ValueError("团队配置必须绑定当前工作区的绝对路径")
        self.endpoint = f"{str(url).rstrip('/')}/v1/{self.project}/{self.user}"
        self.root = (home or Path.home() / ".coforge" / "teams").resolve() / digest(self.endpoint)
        if os.name == "nt" and not str(self.root).startswith("\\\\"):
            self.root = Path("\\\\?\\" + str(self.root))
        self.sessions = self.root / "sessions"

    def agent_options(self):
        return dict(transcript_dir=self.sessions, memory_root=self.root / "memory", actor=self.user)


def snapshot(root):
    def git(*args):
        result = subprocess.run(["git", "-c", "core.fsmonitor=false", *args], cwd=root,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=4)
        if result.returncode:
            return []
        return result.stdout.decode("utf-8", "replace").split("\0")
    paths = git("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--relative", "--name-only",
                "-z", "HEAD", "--", ".")
    paths += git("ls-files", "--others", "--exclude-standard", "-z", "--", ".")
    result = {}
    for path in paths:
        if safe_path(path):
            try:
                stat = (root / path).lstat()
                result[path] = stat.st_mtime_ns, stat.st_size
            except FileNotFoundError:
                result[path] = None
    return result


class Team:
    def __init__(self, config, agent, notify, *, transport=None):
        self.config, self.agent, self.notify = config, agent, notify
        self.replica = Replica(agent.memory.store)
        self.session = agent.memory.store.session
        self.http = httpx.AsyncClient(timeout=3, transport=transport, trust_env=False,
                                      headers={"Authorization": "Bearer " + config.token})
        self.changed = {}
        self.activity = []
        self.alerts = set()
        self.state = "等待连接"
        self.sync_state = "等待同步"
        self.wake = asyncio.Event()
        self.baseline = None
        self.scan = True
        self.jobs = agent.hooks.jobs
        agent.hooks.register(Phase.POST, self.changed_tool)
        agent.hooks.register(Phase.FAILURE, self.changed_tool)

    async def changed_tool(self, event):
        if event.phase == Phase.POST and event.tool in ("write", "edit") and event.content != "Unchanged":
            path = self.agent.workspace.path(json.loads(event.arguments)["path"])
            name = path.relative_to(self.agent.workspace.root).as_posix()
            if safe_path(name):
                self.changed[name] = monotonic()
                self.wake.set()
        elif event.tool == "shell" or event.tool.startswith("mcp__"):
            self.scan = True
            self.wake.set()

    async def post(self, action, body):
        async with asyncio.timeout(5):
            reply = await self.http.post(self.config.endpoint + "/" + action, json=body)
            reply.raise_for_status()
            return reply.json()

    async def presence(self):
        now = monotonic()
        self.changed = {p: t for p, t in self.changed.items() if now - t < TTL}
        sent = dict(list(self.changed.items())[:200])
        self.activity = await self.post("activity", {"session": self.session, "changes": list(sent)})
        for path, stamp in sent.items():
            if self.changed.get(path) == stamp:
                del self.changed[path]
        mine = {r["path"] for r in self.activity if r["session"] == self.session
                and r["user"] == self.config.user}
        modules = {p.rpartition("/")[0] for p in mine if "/" in p}
        alerts = set()
        for row in self.activity:
            if row["session"] == self.session and row["user"] == self.config.user:
                continue
            path = row["path"]
            if path not in mine and path.rpartition("/")[0] not in modules:
                continue
            kind = "同文件" if path in mine else "同目录"
            key = (row["user"], row["session"], path, kind)
            alerts.add(key)
            if key not in self.alerts:
                self.notify(f"{kind}修改提醒 · {row['user']} ({row['session'][:8]}) · {path} · 可继续工作")
        self.alerts = alerts

    async def sync(self):
        if not self.agent.workspace.read_only:
            previous = self.replica.conflicts.copy()
            await self.replica.sync(self.post)
            if self.replica.conflicts and previous != self.replica.conflicts:
                self.notify("记忆存在分叉，已保留双方内容。输入 /team conflicts 查看。")
        await sync_archives(self.config.sessions, self.post)
        if self.agent.evolution:
            await self.agent.evolution.sync()

    async def worker(self, activity):
        delay = 2
        while True:
            try:
                if activity:
                    if self.scan:
                        self.scan = False
                        try:
                            current = await asyncio.to_thread(snapshot, self.agent.workspace.root)
                            if self.baseline is not None:
                                for path, stamp in current.items():
                                    if path not in self.baseline or self.baseline[path] != stamp:
                                        self.changed[path] = monotonic()
                            self.baseline = current
                        except (OSError, subprocess.TimeoutExpired):
                            pass
                    await self.presence()
                    if self.state == "离线":
                        self.notify("协作服务已重连")
                    self.state = "在线"
                else:
                    await self.sync()
                    self.sync_state = "同步正常"
                delay = 2
            except Exception as exc:
                if delay == 2:
                    label = "活动" if activity else "同步"
                    self.notify(f"协作{label}暂不可用 ({type(exc).__name__})，本地继续，后台重试")
                if activity:
                    self.state = "离线"
                    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 403:
                        self.activity.clear()
                else:
                    self.sync_state = "同步待重试"
                delay = min(delay * 2, 30)
            if activity:
                try:
                    await asyncio.wait_for(self.wake.wait(), delay)
                except TimeoutError:
                    pass
                self.wake.clear()
            else:
                await asyncio.sleep(delay)

    async def command(self, text):
        args = text.split()[1:]
        if not args:
            return (f"{self.config.project} · {self.config.user} · {self.state} · {self.sync_state} · "
                    f"{len(self.replica.conflicts)} 处记忆冲突\n"
                    "/team activity | scan | conflicts | resolve 范围 键 local/remote | "
                    "sessions [成员] | show 成员 会话ID [偏移]")
        if args == ["activity"]:
            result = self.activity
        elif args == ["scan"]:
            self.scan = True
            self.wake.set()
            return "已安排 Git 差异检查"
        elif args == ["conflicts"]:
            result = [{"local": local, "remote": remote} for local, remote in self.replica.conflicts.values()]
        elif len(args) == 4 and args[0] == "resolve":
            self.replica.resolve(*args[1:])
            return "已生成合并版本，等待同步"
        elif args[0] == "sessions" and len(args) <= 2:
            result = await self.post("review", {"owner": args[1] if len(args) == 2 else self.config.user})
        elif args[0] == "show" and len(args) in (3, 4):
            result = await self.post("review", {"owner": args[1], "session": args[2],
                                                 "offset": int(args[3]) if len(args) == 4 else 0})
        else:
            raise ValueError("输入 /team 查看命令")
        return json.dumps(result, ensure_ascii=False, indent=2)

    async def __aenter__(self):
        for flag in (True, False):
            self.jobs.start("team", self.worker, flag)
        return self

    async def __aexit__(self, *exc):
        await self.jobs.cancel("team")
        for phase in (Phase.POST, Phase.FAILURE):
            self.agent.hooks.unregister(phase, self.changed_tool)
        try:
            async with asyncio.timeout(1.5):
                async with asyncio.TaskGroup() as group:
                    group.create_task(self.presence())
                    group.create_task(self.sync())
        except Exception:
            self.notify("退出时协作未完全同步，下次启动会继续同步记忆和会话")
        finally:
            await self.http.aclose()
