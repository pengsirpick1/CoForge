import asyncio
import json

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable

from .context.manager import EXECUTE, SEARCH
from .hooks import HookEvent, Hooks, Phase
from .tools import SPECS, ToolFailure, Workspace


def batches(calls, limit=4):
    """Only consecutive, explicitly safe reads may share a batch."""
    if limit < 1:
        raise ValueError("Batch limit must be positive")
    reads = []
    for call in calls:
        spec = SPECS.get(call["function"]["name"])
        if spec and spec.parallel_read:
            reads.append(call)
            if len(reads) == limit:
                yield reads
                reads = []
        else:
            if reads:
                yield reads
                reads = []
            yield [call]
    if reads:
        yield reads


async def execute_batch(workspace: Workspace, batch, results: dict[str, str], hooks: Hooks, pending,
                        *, visible, search, transcript, memory=None, turn_id="", step=0):
    # Preserve already completed results if the turn is interrupted mid-batch.
    async def execute(call):
        fn = call["function"]
        fields = dict(tool=fn["name"], call_id=call["id"], arguments=fn["arguments"], turn_id=turn_id, step=step)
        try:
            args = json.loads(fn["arguments"])
            name = fn["name"]
            if name == EXECUTE:
                if (name not in visible or not isinstance(args, dict) or set(args) != {"name", "arguments"}
                        or not isinstance(args["name"], str) or not args["name"].startswith("mcp__")
                        or not isinstance(args["arguments"], dict)):
                    raise ValueError("Expected a discovered MCP name and arguments object")
                name, args = args["name"], args["arguments"]
                fields.update(tool=name, arguments=json.dumps(args, ensure_ascii=False))
            elif EXECUTE in visible and name.startswith("mcp__"):
                raise ValueError("Direct MCP tool not exposed. Use tool_search then tool_execute.")
            denial = await hooks.emit(HookEvent(Phase.PRE, **fields))
            if pending:
                return
            if denial:
                result = ToolFailure(f"Blocked by PreToolUse: {denial}")
            elif name not in visible:
                result = ToolFailure("Error: tool not exposed for this request. "
                                     "Use tool_search if available, then wait for the next request.")
            elif fn["name"] == SEARCH:
                result = search(**args)
            elif fn["name"] == "read_transcript":
                result = transcript.read(**args)
            elif fn["name"] == "memory_read":
                result = transcript.artifacts.capture([memory.read(**args)])
            elif fn["name"] == "read_result":
                result = await asyncio.to_thread(transcript.artifacts.read, **args)
            else:
                if name.startswith("mcp__"):
                    schema = next((s["function"]["parameters"] for s in workspace.schemas
                                   if s["function"]["name"] == name), None)
                    if schema is None or name not in workspace.mcp.routes:
                        raise ValueError("MCP tool no longer available")
                    if fn["name"] == EXECUTE:
                        try:
                            Draft202012Validator.check_schema(schema)
                            Draft202012Validator(schema, registry=Registry()).validate(args)
                        except (ValidationError, SchemaError, Unresolvable, RecursionError):
                            raise ValueError("Arguments do not match local MCP schema") from None
                result = await workspace.execute(name, args, store=transcript.artifacts)
        except (ValueError, TypeError, OSError) as exc:
            result = ToolFailure(f"Error: {exc}")
        results[call["id"]] = result
        phase = Phase.FAILURE if isinstance(result, ToolFailure) else Phase.POST
        await hooks.emit(HookEvent(phase, content=result, **fields))

    if len(batch) == 1:
        await execute(batch[0])
    else:
        async with asyncio.TaskGroup() as group:
            for call in batch:
                group.create_task(execute(call))
