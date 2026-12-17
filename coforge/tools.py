import asyncio
from dataclasses import dataclass
import difflib
import inspect
import itertools
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from .context.artifacts import LIMIT

SKIP = {".git", ".venv", ".coforge", "node_modules", "__pycache__", "mcp.local.json"}
READ_ONLY = frozenset({"read", "glob", "grep"})


class ToolFailure(str):
    """A failed operation whose text can be returned directly to the model."""


@dataclass(frozen=True)
class ToolSpec:
    description: str
    required: tuple[str, ...]
    parallel_read: bool = False


SPECS = {
    "read": ToolSpec("Read a UTF-8 file. Optional start is a 1-based line number and limit is a line count.",
                     ("path",), parallel_read=True),
    "write": ToolSpec("Create a new UTF-8 file. Never overwrites.", ("path", "content")),
    "edit": ToolSpec("Replace one unique literal occurrence in a UTF-8 file.", ("path", "old", "new")),
    "glob": ToolSpec("List matching files recursively, e.g. *.py or src/**/*.py.",
                     ("pattern",), parallel_read=True),
    "grep": ToolSpec("Search UTF-8 files recursively for a literal substring.",
                     ("text",), parallel_read=True),
    "shell": ToolSpec("Run one command with user approval, 60 second timeout.", ("command",)),
}


def schema(name, description, required):
    props = {field: {"type": "string"} for field in required}
    if name == "read":
        props["start"] = {"type": "integer", "minimum": 1}
        props["limit"] = {"type": "integer", "minimum": 1}
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": props,
                       "required": required, "additionalProperties": False},
    }}


SCHEMAS = [schema(name, spec.description, list(spec.required)) for name, spec in SPECS.items()]


def hidden(part):
    return part.lower() in SKIP or part.lower().startswith(".env")


def collect_lines(lines, store):
    def chunks():
        for index, line in enumerate(lines):
            if index:
                yield "\n"
            yield line
    return store.capture(chunks()) if store else "\n".join(lines)


def collect_log(log, status, failed, code, store):
    with log:
        chunks = itertools.chain([status + "\n"], iter(lambda: log.read(65536), ""))
        return store.capture(chunks, failed=failed, exit_code=code) if store else "".join(chunks)


class Workspace:
    def __init__(self, root: Path, approve, *, mcp=None, read_only=False):
        self.read_only = read_only
        self.mcp = mcp
        self.root = root.resolve(strict=True)
        self.approve = approve
        self.shell = (shutil.which("pwsh") or "powershell.exe") if os.name == "nt" else "/bin/bash"

    @property
    def schemas(self):
        if self.read_only:
            return [s for s in SCHEMAS if s["function"]["name"] in READ_ONLY]
        return SCHEMAS + (self.mcp.schemas if self.mcp else [])

    def path(self, path):
        if not path or Path(path).anchor or (os.name == "nt" and ":" in path):
            raise ValueError("Expected a relative path")
        target = (self.root / path).resolve()
        relative = target.relative_to(self.root)
        if not relative.parts or any(hidden(p) for p in relative.parts):
            raise ValueError("Restricted path")
        return target

    def files(self):
        for directory, dirs, files in self.root.walk():
            dirs[:] = [d for d in dirs if not hidden(d) and not (directory / d).is_junction()]
            for name in files:
                file = directory / name
                if not hidden(name) and file.is_file() and not file.is_symlink():
                    yield file

    @staticmethod
    def load(file):
        if file.stat().st_size > 2_000_000:
            raise ValueError("File exceeds 2 MB")
        return file.read_bytes().decode("utf-8")

    def read(self, path, start=1, limit=None, *, store=None):
        if type(start) is not int or start < 1:
            raise ValueError("Invalid start line")
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ValueError("Invalid line limit")
        with self.path(path).open(encoding="utf-8") as f:
            lines = itertools.islice(f, start-1, None if limit is None else start-1+limit)
            return collect_lines((f"{i}: {line.rstrip(chr(10))}" for i, line in enumerate(lines, start)), store)

    def glob(self, pattern, *, store=None):
        return collect_lines(self.search(pattern=pattern), store)

    def grep(self, text, *, store=None):
        if not text:
            raise ValueError("Empty search")
        return collect_lines(self.search(text=text), store)

    def search(self, pattern=None, text=None):
        for file in self.files():
            rel = file.relative_to(self.root)
            if pattern is not None:
                if rel.match(pattern) or ("/" in pattern and rel.full_match(pattern)):
                    yield rel.as_posix()
            else:
                try:
                    with file.open(encoding="utf-8") as f:
                        for n, line in enumerate(f, 1):
                            if text in line:
                                yield f"{rel.as_posix()}:{n}: {line.rstrip(chr(10))}"
                except (OSError, ValueError):
                    continue

    async def confirm(self, preview):
        answer = self.approve(preview)
        return await answer if inspect.isawaitable(answer) else answer

    async def write(self, path, content):
        file = self.path(path)
        if file.exists():
            raise ValueError("Already exists, use edit")
        if not await self.confirm(f"Create {file}\n{content}"):
            return ToolFailure("Denied by user")
        file.parent.mkdir(parents=True, exist_ok=True)
        with file.open("xb") as output:
            output.write(content.encode("utf-8"))
        return f"Created {path}"

    async def edit(self, path, old, new):
        file = self.path(path)
        original = self.load(file)
        newline = "\r\n" if "\r\n" in original else "\n"
        old, new = (s.replace("\r\n", "\n").replace("\n", newline) for s in (old, new))
        if not old or original.count(old) != 1:
            raise ValueError("old must match exactly once")
        updated = original.replace(old, new, 1)
        if original == updated:
            return "Unchanged"
        diff = difflib.unified_diff(original.splitlines(True), updated.splitlines(True),
                                    fromfile=path, tofile=path)
        if not await self.confirm(f"Edit {file}\n" + "\n".join(line.rstrip("\r\n") for line in diff)):
            return ToolFailure("Denied by user")
        with tempfile.NamedTemporaryFile(dir=file.parent, delete=False) as tmp:
            temp = Path(tmp.name)
        try:
            temp.write_bytes(updated.encode("utf-8"))
            shutil.copymode(file, temp)
            if self.load(file) != original:
                raise ValueError("File changed, read again")
            temp.replace(file)
        finally:
            temp.unlink(missing_ok=True)
        return f"Edited {path}"

    async def run_command(self, command, *, store=None):
        if not await self.confirm(f"Shell (unsandboxed) {self.root}\n{command}"):
            return ToolFailure("Denied by user")
        if os.name == "nt":
            args = [self.shell, "-NoProfile", "-NonInteractive", "-Command",
                    "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + command]
        else:
            args = [self.shell, "-c", command]
        env = os.environ.copy()
        env.pop("DEEPSEEK_API_KEY", None)
        env.pop("GITHUB_TOKEN", None)
        with tempfile.TemporaryFile() as log:
            proc = await asyncio.create_subprocess_exec(
                *args, cwd=self.root, env=env, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT)
            timed_out = False
            try:
                await asyncio.wait_for(proc.wait(), timeout=60)
            except TimeoutError:
                timed_out = True
            finally:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    await proc.wait()
            log.seek(0)
            failed = timed_out or proc.returncode != 0
            status = "Error: shell timeout after 60s" if timed_out else f"exit={proc.returncode}"
            reader = os.fdopen(os.dup(log.fileno()), "r", encoding="utf-8", errors="replace", newline="")
            output = await asyncio.to_thread(collect_log, reader, status, failed, proc.returncode, store)
            return ToolFailure(output) if failed else output

    async def _builtin(self, name, args, store):
        if name not in SPECS:
            raise ValueError("Unknown tool or invalid arguments")
        if any(not isinstance(args.get(k), str) for k in SPECS[name].required):
            raise ValueError("Missing or invalid string arguments")
        if name == "shell":
            result = await self.run_command(**args, store=store)
        # Interactive approval must run on the terminal thread in this single-turn CLI.
        elif name in ("read", "glob", "grep"):
            result = await asyncio.to_thread(getattr(self, name), **args, store=store)
        else:
            result = await getattr(self, name)(**args)
        return result

    async def execute(self, name, args, *, store=None):
        if not isinstance(args, dict):
            raise ValueError("Expected a JSON object")
        if self.mcp and name in self.mcp.routes:
            result = await self.mcp.call(name, args, self.confirm)
        else:
            result = await self._builtin(name, args, store)
        if store and len(result) > LIMIT:
            failed = isinstance(result, ToolFailure)
            ref = await asyncio.to_thread(store.capture, [result], failed=failed)
            return ToolFailure(ref) if failed else ref
        return result or "(empty)"
