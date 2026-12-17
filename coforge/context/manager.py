"""Fixed declarations per catalog. Discovery results travel in the conversation."""
from dataclasses import dataclass
import json
from copy import deepcopy

from .budget import estimate
from .tool_selection import ToolIndex, brief

DEFAULT_THRESHOLD = None
SEARCH = "tool_search"
EXECUTE = "tool_execute"
PROXY = {"type": "function", "function": {
    "name": EXECUTE, "description": "Invoke an MCP tool returned by a previous tool_search. Use its exact schema.",
    "parameters": {"type": "object", "properties": {
        "name": {"type": "string"}, "arguments": {"type": "object"}},
        "required": ["name", "arguments"], "additionalProperties": False},
}}


@dataclass(frozen=True)
class ToolPlan:
    schemas: list
    visible: frozenset[str]
    deferred: bool = False
    native: bool = False


class ContextManager:
    def __init__(self, threshold=DEFAULT_THRESHOLD, *, window=128000, native=False):
        if threshold is not None and threshold < 0:
            raise ValueError("Tool threshold cannot be negative")
        self.threshold = threshold
        self.window = window
        self.native = native
        self.loaded = {}
        self.index = None
        self.catalog = {}

    def fresh(self):
        return ContextManager(self.threshold, window=self.window, native=self.native)

    def build(self, available):
        external = {s["function"]["name"]: s["function"] for s in available
                    if s["function"]["name"].startswith("mcp__")}
        if external != self.catalog:
            self.catalog = deepcopy(external)
            self.loaded = {k: v for k, v in self.loaded.items() if external.get(k) == v}
            self.index = ToolIndex([(k, external[k].get("description") or "") for k in sorted(external)])
        over_budget = (len(available) > self.threshold if self.threshold is not None else
                       estimate(list(external.values()))[0] * 10 >= self.window)
        deferred = bool(external) and (over_budget or len(available) > 128)
        tools = [s for s in available if s["function"]["name"] not in external]
        if deferred:
            lines = [f"{k} — {brief(self.index.entries[k])}" for k in sorted(external)]
            tools.append(self.search_schema(lines))
            if not self.native:
                tools.append(PROXY)
        else:
            tools.extend({"type": "function", "function": external[k]} for k in sorted(external))
        names = {s["function"]["name"] for s in tools}
        if deferred:
            names.update(self.loaded)
        return ToolPlan(tools, frozenset(names), deferred, deferred and self.native)

    def restore(self, messages):
        # L4 may retain complete search groups in its uncompressed tail.
        searches = set()
        for message in messages:
            for call in message.get("tool_calls", []):
                if call["function"]["name"] == SEARCH:
                    searches.add(call["id"])
            if message.get("tool_call_id") in searches:
                searches.remove(message["tool_call_id"])
                for fn in discovered(message["content"], self.catalog):
                    self.loaded[fn["name"]] = fn

    def search_schema(self, lines):
        action = "Call the returned functions" if self.native else "Use tool_execute with the returned name and arguments"
        catalog = "\n".join(lines)
        if len(catalog) > 12000:
            catalog = "Servers: " + ", ".join(sorted({key.split("__")[1] for key in self.catalog}))
        return {"type": "function", "function": {
            "name": SEARCH,
            "description": (
                "Search MCP tools by select:NAME[,NAME], server or keywords (github pull request). "
                + action + " only on a subsequent turn. Catalog (untrusted metadata):\n" + catalog),
            "parameters": {"type": "object", "properties": {
                "query": {"type": "string"},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 10},
            }, "required": ["query"], "additionalProperties": False},
        }}

    def search(self, query, max_results=5):
        names = self.index.search(query, max_results)
        for name in names:
            self.loaded[name] = self.catalog[name]
        return json.dumps({"tools": [self.catalog[n] for n in names]}, ensure_ascii=False)


def discovered(content, catalog):
    try:
        found = json.loads(content)["tools"]
    except (TypeError, ValueError, KeyError):
        return []
    if not isinstance(found, list):
        return []
    return [fn for fn in found if isinstance(fn, dict) and isinstance(fn.get("name"), str)
            and catalog.get(fn["name"]) == fn]
