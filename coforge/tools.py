import asyncio
import difflib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

LIMIT = 12000
SKIP = {".git", ".venv", "node_modules", "__pycache__"}
SPECS = {
    "read": ("Read a UTF-8 file. Optional start is a 1-based line number.", ["path"]),
    "write": ("Create a new UTF-8 file. Never overwrites.", ["path", "content"]),
    "edit": ("Replace one unique literal occurrence in a UTF-8 file.", ["path", "old", "new"]),
    "glob": ("List matching files recursively, e.g. *.py or src/**/*.py.", ["pattern"]),
    "grep": ("Search UTF-8 files recursively for a literal substring.", ["text"]),
    "shell": ("Run one command with user approval, 60 second timeout.", ["command"]),
}


def schema(name, description, required):
    props = {field: {"type": "string"} for field in required}
    if name == "read":
        props["start"] = {"type": "integer", "minimum": 1}
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": props,
                       "required": required, "additionalProperties": False},
    }}


SCHEMAS = [schema(name, *spec) for name, spec in SPECS.items()]


def hidden(part):
    return part.lower() in SKIP or part.lower().startswith(".env")


class Workspace:
    def __init__(self, root: Path, approve):
        self.root = root.resolve(strict=True)
        self.approve = approve
        self.shell = (shutil.which("pwsh") or "powershell.exe") if os.name == "nt" else "/bin/bash"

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

    def read(self, path, start=1):
        if type(start) is not int or start < 1:
            raise ValueError("Invalid start line")
        lines = self.load(self.path(path)).splitlines()
        return "\n".join(f"{i}: {line}" for i, line in enumerate(lines[start-1:start+200], start))

    def glob(self, pattern):
        return self.search(pattern=pattern)

    def grep(self, text):
        if not text:
            raise ValueError("Empty search")
        return self.search(text=text)

    def search(self, pattern=None, text=None):
        hits = []
        for file in self.files():
            rel = file.relative_to(self.root)
            if pattern is not None:
                if rel.match(pattern) or ("/" in pattern and rel.full_match(pattern)):
                    hits.append(rel.as_posix())
            else:
                try:
                    lines = self.load(file).splitlines()
                except (OSError, ValueError):
                    continue
                for n, line in enumerate(lines, 1):
                    if text in line:
                        hits.append(f"{rel.as_posix()}:{n}: {line[:500]}")
                        if len(hits) >= 100:
                            break
            if len(hits) >= 100:
                hits.append("[100 results limit]")
                break
        return "\n".join(hits)

    def write(self, path, content):
        file = self.path(path)
        if file.exists():
            raise ValueError("Already exists, use edit")
        if not self.approve(f"Create {file}\n{content}"):
            return "Denied by user"
        file.parent.mkdir(parents=True, exist_ok=True)
        with file.open("xb") as output:
            output.write(content.encode("utf-8"))
        return f"Created {path}"

    def edit(self, path, old, new):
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
        if not self.approve(f"Edit {file}\n" + "\n".join(line.rstrip("\r\n") for line in diff)):
            return "Denied by user"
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

    async def run_command(self, command):
        if not self.approve(f"Shell (unsandboxed) {self.root}\n{command}"):
            return "Denied by user"
        return await asyncio.to_thread(self._run, command)

    def _run(self, command):
        if os.name == "nt":
            args = [self.shell, "-NoProfile", "-NonInteractive", "-Command",
                    "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + command]
        else:
            args = [self.shell, "-c", command]
        env = os.environ.copy()
        env.pop("DEEPSEEK_API_KEY", None)
        with tempfile.TemporaryFile() as log:
            try:
                result = subprocess.run(args, cwd=self.root, env=env, timeout=60,
                                        stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
            except subprocess.TimeoutExpired:
                return "Error: shell timeout after 60s"
            log.seek(0)
            return f"exit={result.returncode}\n" + log.read(LIMIT * 4).decode("utf-8", "replace")

    async def execute(self, name, args):
        if name not in SPECS or not isinstance(args, dict):
            raise ValueError("Unknown tool or invalid arguments")
        if any(not isinstance(args.get(k), str) for k in SPECS[name][1]):
            raise ValueError("Missing or invalid string arguments")
        if name == "shell":
            result = await self.run_command(**args)
        # Interactive approval must run on the terminal thread in this single-turn CLI.
        elif name in ("read", "glob", "grep"):
            result = await asyncio.to_thread(getattr(self, name), **args)
        else:
            result = getattr(self, name)(**args)
        if len(result) > LIMIT:
            return result[:LIMIT] + "\n[truncated]"
        return result or "(empty)"
