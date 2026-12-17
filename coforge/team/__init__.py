"""Shared wire validation. No model-facing write endpoints."""
from pathlib import PurePosixPath
import re

from ..memory.store import SECRET, validate
from ..tools import hidden

TTL = 300


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", value):
        raise ValueError("Invalid identifier")
    return value


def safe_path(value):
    if not isinstance(value, str) or not value or len(value) > 512:
        return False
    path = PurePosixPath(value)
    return (bool(path.parts) and not path.is_absolute() and path.as_posix() == value
            and not any(c in value for c in "\\:\r\n\0") and not SECRET.search(value)
            and all(p != ".." and not hidden(p) for p in path.parts))


def revision(item):
    scope, key, text = item["scope"], item["key"], item["text"]
    if scope not in ("user", "project"):
        raise ValueError("Unknown scope")
    validate(scope, key, 0, text if text is not None else "delete", item["reason"])
    identifier(item["id"])
    identifier(item["session"])
    if item["parent"] is not None:
        identifier(item["parent"])
    if item["source"] not in ("manual", "rollback", "rsi", "dreaming", "merge"):
        raise ValueError("Unknown source")
    if not isinstance(item["evidence"], list) or len(item["evidence"]) > 100:
        raise ValueError("Invalid evidence")
    if item["source"] in ("dreaming", "rsi") and not item["evidence"]:
        raise ValueError("Automatic edits require evidence")
    if any(type(v) is not int and (not isinstance(v, str) or len(v) > 128 or SECRET.search(v))
           for v in item["evidence"]):
        raise ValueError("Invalid reference")
    if item["model"] is not None and (not isinstance(item["model"], str)
                                      or len(item["model"]) > 128 or SECRET.search(item["model"])):
        raise ValueError("Invalid model")
    return {k: item[k] for k in ("scope", "key", "text", "reason", "session", "source",
                                 "evidence", "model", "id", "parent")}
