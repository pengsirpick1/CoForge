"""Map our transcript to stateless Responses requests without moving discovered tools."""
import json
from types import SimpleNamespace

from .manager import SEARCH, discovered


def declarations(schemas):
    tools = []
    for schema in schemas:
        fn = schema["function"]
        if fn["name"] == SEARCH:
            tools.append(dict(type="tool_search", execution="client",
                              description=fn["description"], parameters=fn["parameters"]))
        else:
            tools.append(dict(type="function", **fn))
    return tools


def inputs(messages, catalog):
    items = []
    searches = set()
    for message in messages:
        if message["role"] == "tool":
            key = message["tool_call_id"]
            if key in searches:
                searches.remove(key)
                tools = [dict(type="function", **fn) for fn in discovered(message["content"], catalog)]
                items.append(dict(type="tool_search_output", execution="client", call_id=key, tools=tools))
            else:
                items.append(dict(type="function_call_output", call_id=key, output=message["content"]))
            continue
        if message["content"] or not message.get("tool_calls"):
            items.append(dict(role=message["role"], content=message["content"]))
        for call in message.get("tool_calls", []):
            fn = call["function"]
            if fn["name"] == SEARCH:
                searches.add(call["id"])
                items.append(dict(type="tool_search_call", execution="client", call_id=call["id"],
                                  arguments=json.loads(fn["arguments"])))
            else:
                items.append(dict(type="function_call", call_id=call["id"], **fn))
    return items


async def create(client, model, messages, schemas, catalog, output):
    return await client.responses.create(
        model=model, reasoning={"effort": "none"}, stream=True, store=False,
        input=inputs(messages, catalog), tools=declarations(schemas), max_output_tokens=output)


def completed(response, parts):
    for index, item in enumerate(response.output):
        if item.type not in ("tool_search_call", "function_call"):
            continue
        if item.type == "tool_search_call":
            name, args = SEARCH, json.dumps(item.arguments, ensure_ascii=False)
        else:
            name, args = item.name, item.arguments
        parts[index] = dict(id=item.call_id, type="function", function=dict(name=name, arguments=args))
    usage = response.usage
    if usage:
        return SimpleNamespace(prompt_tokens=usage.input_tokens, completion_tokens=usage.output_tokens,
                               prompt_tokens_details=getattr(usage, "input_tokens_details", None),
                               prompt_cache_hit_tokens=getattr(usage, "prompt_cache_hit_tokens", None))

