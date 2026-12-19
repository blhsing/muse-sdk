"""Client-side tool calling via prompt emulation.

The muse.ai gateway has no native function-calling protocol: the agent
runs its own tools server-side. Tool support here is therefore an
emulation -- tool definitions and a strict JSON output contract go into
the prompt, and the reply is parsed back into structured calls. The JSON
shape is deliberately the same one CopilotManager's Muse provider uses:

    {"tool_calls": [{"name": "get_weather", "arguments": {"city": "Taipei"}}]}

A reply that does not parse as exactly that shape (or names an unknown
tool) is treated as an ordinary text answer, never as a call.
"""
from __future__ import annotations

import dataclasses
import inspect
import json
import re
import typing
import uuid


@dataclasses.dataclass
class ToolCall:
    name: str
    arguments: dict = dataclasses.field(default_factory=dict)
    id: str = dataclasses.field(
        default_factory=lambda: "call_" + uuid.uuid4().hex[:16])

    def to_dict(self):
        return {"id": self.id, "type": "function",
                "function": {"name": self.name,
                             "arguments": json.dumps(self.arguments,
                                                     ensure_ascii=False)}}


@dataclasses.dataclass
class ToolDef:
    name: str
    description: str = ""
    parameters: dict = dataclasses.field(
        default_factory=lambda: {"type": "object", "properties": {}})
    fn: object = None  # callable when defined from a Python function

    def to_dict(self):
        return {"type": "function",
                "function": {"name": self.name,
                             "description": self.description,
                             "parameters": self.parameters}}


_NODE_ARG_TYPES = {
    "string": 1,
    "integer": 2,
    "number": 3,
    "boolean": 4,
    "object": 5,
    "array": 6,
}
_NODE_IDENTIFIER = re.compile(r"^[a-z0-9_.-]{1,64}$")


def desktop_device_commands(tool_defs):
    """Map function definitions to Muse Desktop's device-command schema.

    Desktop registers tools as ``device_commands`` with typed, flat
    required/optional argument maps.  Nested JSON schemas are represented
    by their top-level ``object`` or ``array`` type; the gateway validates
    the invocation payload itself.
    """
    commands = {}
    for tool in tool_defs:
        if (not isinstance(tool.name, str)
                or not _NODE_IDENTIFIER.fullmatch(tool.name)):
            raise ValueError(
                f"Desktop tool names must be 1-64 lowercase letters, "
                f"numbers, dots, underscores or hyphens: {tool.name!r}")
        parameters = tool.parameters or {}
        if not isinstance(parameters, dict):
            raise ValueError(
                f"tool {tool.name!r} parameters must be an object")
        properties = parameters.get("properties") or {}
        required = parameters.get("required") or []
        if not isinstance(properties, dict):
            raise ValueError(
                f"tool {tool.name!r} parameters.properties must be an object")
        if not isinstance(required, list) or any(
                not isinstance(name, str) for name in required):
            raise ValueError(
                f"tool {tool.name!r} parameters.required must be a list")
        unknown_required = set(required) - set(properties)
        if unknown_required:
            raise ValueError(
                f"tool {tool.name!r} requires undefined parameters: "
                f"{sorted(unknown_required)!r}")

        argument_groups = {"required": {}, "optional": {}}
        for name, schema in properties.items():
            if not isinstance(name, str) or not _NODE_IDENTIFIER.fullmatch(name):
                raise ValueError(
                    f"Desktop parameter names must be 1-64 lowercase "
                    f"letters, numbers, dots, underscores or hyphens: {name!r}")
            if not isinstance(schema, dict):
                raise ValueError(
                    f"tool {tool.name!r} parameter {name!r} must have a schema")
            type_name = schema.get("type")
            if isinstance(type_name, list):
                non_null = [item for item in type_name if item != "null"]
                type_name = non_null[0] if len(non_null) == 1 else None
            arg_type = _NODE_ARG_TYPES.get(type_name)
            if arg_type is None:
                raise ValueError(
                    f"Desktop tool parameter {tool.name}.{name} needs one "
                    "of the supported JSON types: string, integer, number, "
                    "boolean, object or array")
            descriptor = {"type": arg_type}
            description = schema.get("description")
            if isinstance(description, str) and description:
                descriptor["description"] = description
            group = "required" if name in required else "optional"
            argument_groups[group][name] = descriptor

        commands[tool.name] = {
            "description": tool.description,
            **argument_groups,
            "permissions": [],
        }
    return commands


_TYPE_MAP = {str: "string", int: "integer", float: "number",
             bool: "boolean", list: "array", dict: "object"}


def _schema_for_annotation(ann):
    if ann is inspect.Parameter.empty:
        return {}
    origin = typing.get_origin(ann)
    if origin in (list, tuple, set):
        args = typing.get_args(ann)
        return {"type": "array",
                "items": _schema_for_annotation(args[0]) if args else {}}
    if origin is dict:
        return {"type": "object"}
    if origin is typing.Union:
        args = [a for a in typing.get_args(ann) if a is not type(None)]
        return _schema_for_annotation(args[0]) if len(args) == 1 else {}
    return {"type": _TYPE_MAP[ann]} if ann in _TYPE_MAP else {}


def tool_from_callable(fn):
    """Derive a ToolDef from a function: name, docstring, type hints."""
    hints = {}
    try:
        hints = typing.get_type_hints(fn)
    except Exception:  # noqa: BLE001 - unresolved annotations degrade
        hints = {}
    props, required = {}, []
    for name, param in inspect.signature(fn).parameters.items():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL,
                          inspect.Parameter.VAR_KEYWORD):
            continue
        props[name] = _schema_for_annotation(hints.get(name, param.annotation))
        if param.default is inspect.Parameter.empty:
            required.append(name)
    doc = (inspect.getdoc(fn) or "").strip()
    return ToolDef(name=fn.__name__, description=doc.split("\n")[0] if doc else "",
                   parameters={"type": "object", "properties": props,
                               "required": required},
                   fn=fn)


def normalize_tools(tools):
    """Accept callables, OpenAI-shaped dicts, or simplified dicts."""
    out = []
    for tool in tools or []:
        if isinstance(tool, ToolDef):
            out.append(tool)
        elif callable(tool):
            out.append(tool_from_callable(tool))
        elif isinstance(tool, dict):
            fn = tool.get("function") if tool.get("type") == "function" else tool
            if not isinstance(fn, dict) or not fn.get("name"):
                raise ValueError(f"tool definition missing name: {tool!r}")
            out.append(ToolDef(
                name=fn["name"], description=fn.get("description") or "",
                parameters=fn.get("parameters")
                or {"type": "object", "properties": {}}))
        else:
            raise ValueError(f"unsupported tool definition: {tool!r}")
    names = [t.name for t in out]
    if len(names) != len(set(names)):
        raise ValueError(f"duplicate tool names: {names}")
    return out


def normalize_tool_choice(tool_choice, tool_defs):
    """Return None (auto) | 'none' | 'required' | a tool name."""
    if tool_choice is None or tool_choice == "auto":
        return None
    if tool_choice in ("none", "required"):
        return tool_choice
    name = None
    if isinstance(tool_choice, str):
        name = tool_choice
    elif isinstance(tool_choice, dict):
        name = (tool_choice.get("function") or {}).get("name") \
            or tool_choice.get("name")
    if name and name in {t.name for t in tool_defs}:
        return name
    raise ValueError(f"unknown tool_choice {tool_choice!r}")


def tools_instruction(tool_defs, tool_choice=None):
    lines = [
        "",
        "",
        "You have access to the following client-side tools. They are "
        "executed by the calling program, not by you:",
    ]
    for t in tool_defs:
        lines.append(json.dumps(
            {"name": t.name, "description": t.description,
             "parameters": t.parameters}, ensure_ascii=False))
    lines.append(
        'To call one or more tools, reply with ONLY a single JSON object '
        'of exactly this shape, no prose, no markdown fences: '
        '{"tool_calls": [{"name": "<tool name>", "arguments": {...}}]}. '
        "Arguments must match the tool's parameter schema. You may call "
        "multiple tools in one reply by listing several entries.")
    if tool_choice == "required":
        lines.append("You MUST call at least one tool in this reply.")
    elif tool_choice not in (None, "none"):
        lines.append(f"You MUST call the tool named {tool_choice!r} "
                     "in this reply.")
    else:
        lines.append(
            "If no tool is needed, answer normally in plain text. Never "
            "mix a tool call with prose in the same reply.")
    return "\n".join(lines)


def parse_tool_calls(text, tool_defs):
    """Parse a reply into ToolCalls, or None if it is a text answer."""
    if not tool_defs:
        return None
    raw = (text or "").strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", raw, re.S)
    candidate = fence.group(1) if fence else raw
    try:
        value = json.loads(candidate)
    except ValueError:
        return None
    if not isinstance(value, dict) or set(value) != {"tool_calls"}:
        return None
    calls = value["tool_calls"]
    if not isinstance(calls, list) or not calls:
        return None
    known = {t.name for t in tool_defs}
    out = []
    for call in calls:
        if not isinstance(call, dict) or call.get("name") not in known:
            return None
        args = call.get("arguments") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                return None
        if not isinstance(args, dict):
            return None
        out.append(ToolCall(name=call["name"], arguments=args))
    return out


def tool_results_prompt(results, tool_defs, tool_choice=None):
    """results: list of (ToolCall, result_text, error_text_or_None)."""
    lines = ["Tool results:"]
    for call, result, error in results:
        payload = {"name": call.name}
        if error is not None:
            payload["error"] = error
        else:
            payload["result"] = result
        lines.append(json.dumps(payload, ensure_ascii=False, default=str))
    lines.append(
        "Continue based on these results. Call more tools only if needed; "
        "otherwise give the final answer in plain text.")
    if tool_choice not in (None, "none"):
        # A forced choice applies to the first reply only; after results
        # the model must be free to answer.
        pass
    return "\n".join(lines) + tools_instruction(tool_defs)
