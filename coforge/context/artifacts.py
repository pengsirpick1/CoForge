"""Spill large text results to a session-private directory before model delivery."""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import tempfile
from threading import Lock
from uuid import uuid4

LIMIT = 12_000
PAGE = 8_000


@dataclass(frozen=True)
class Artifact:
    path: Path
    digest: str
    chars: int
    size: int


class ArtifactStore:
    def __init__(self, session: Path, *, quota=256 * 1024 * 1024):
        self.directory = session / "artifacts"
        self.directory.mkdir(mode=0o700)
        self.entries = {}
        self.quota = quota
        self.used = 0
        self.lock = Lock()

    def capture(self, chunks, *, failed=False, exit_code=None):
        """Keep small results inline. Publish a reference only after a verified write."""
        pending = []
        chars = size = newlines = 0
        trailing = False
        digest = hashlib.sha256()
        handle = temp = None
        try:
            for chunk in chunks:
                if not chunk:
                    continue
                chars += len(chunk)
                newlines += chunk.count("\n")
                trailing = chunk.endswith("\n")
                if chars <= LIMIT:
                    pending.append(chunk)
                    continue
                if handle is None:
                    handle = tempfile.NamedTemporaryFile(dir=self.directory, delete=False)
                    temp = Path(handle.name)
                    chunk = "".join(pending) + chunk
                raw = chunk.encode("utf-8")
                with self.lock:
                    if self.used + len(raw) > self.quota:
                        raise ValueError("Session artifact quota exceeded. Result not saved. "
                                         "The tool may already have run. Verify state before retrying.")
                    self.used += len(raw)
                    size += len(raw)
                handle.write(raw)
                digest.update(raw)
            if handle is None:
                return "".join(pending)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            with temp.open("rb") as saved:
                if hashlib.file_digest(saved, "sha256").digest() != digest.digest():
                    raise OSError("Artifact verification failed")
            key = "art_" + uuid4().hex
            target = self.directory / f"{key}.txt"
            temp.replace(target)
            temp = None
            self.entries[key] = Artifact(target, digest.hexdigest(), chars, size)
            reference = {"artifact_id": key, "status": "failure" if failed else "success",
                         "total_chars": chars, "total_lines": newlines + int(not trailing),
                         "size_bytes": size, "sha256": digest.hexdigest(),
                         "retrieval_tool": "read_result"}
            if exit_code is not None:
                reference["exit_code"] = exit_code
            return json.dumps(reference, separators=(",", ":"))
        finally:
            if temp is not None:
                with self.lock:
                    self.used -= size
                try:
                    handle.close()
                finally:
                    temp.unlink(missing_ok=True)

    def read(self, artifact_id, offset=0, limit=4000):
        if not isinstance(artifact_id, str) or artifact_id not in self.entries:
            raise ValueError("Unknown artifact in this session")
        entry = self.entries[artifact_id]
        if type(offset) is not int or not 0 <= offset < entry.chars:
            raise ValueError("Offset outside result")
        if type(limit) is not int or not 1 <= limit <= PAGE:
            raise ValueError(f"Expected limit 1..{PAGE}")
        if entry.path.resolve().parent != self.directory or entry.path.is_symlink():
            raise ValueError("Invalid artifact path")
        # Verify and extract in one pass, without loading the entire result into memory.
        digest = hashlib.sha256()
        page = []
        position = 0
        with entry.path.open("r", encoding="utf-8", newline="") as f:
            while chunk := f.read(65536):
                digest.update(chunk.encode("utf-8"))
                if position < offset + limit and position + len(chunk) > offset:
                    page.append(chunk[max(0, offset-position):offset+limit-position])
                position += len(chunk)
        if digest.hexdigest() != entry.digest:
            raise ValueError("Artifact integrity check failed")
        end = min(entry.chars, offset + limit)
        return f"Characters [{offset},{end}) of {entry.chars}\n" + "".join(page)


RESULT_SCHEMA = {"type": "function", "function": {
    "name": "read_result",
    "description": "Read a page of a saved tool result using its artifact_id. Offset counts Unicode characters from 0.",
    "parameters": {"type": "object", "required": ["artifact_id"], "additionalProperties": False,
                   "properties": {"artifact_id": {"type": "string"},
                                  "offset": {"type": "integer", "minimum": 0},
                                  "limit": {"type": "integer", "minimum": 1, "maximum": PAGE}}},
}}
