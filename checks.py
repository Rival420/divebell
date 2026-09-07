"""
Passive checks: everything that can be concluded from what a server published,
without sending another byte.

These are pure functions over an enumeration result. Keeping them separate from
the network probes makes them trivially testable and makes the seam obvious —
anything in here reads, nothing in here sends.

Every finding cites the requirement it rests on. A finding without a citation is
an opinion, and an operator cannot argue an opinion with a vendor.
"""

from __future__ import annotations

import re
from typing import Any, Iterator

# Values that must not be mirrored into HTTP headers, where every intermediary
# on the path can read them.
SENSITIVE_PARAM = re.compile(
    r"(pass(word|wd|phrase)?|secret|token|api[-_ ]?key|credential|bearer|"
    r"private[-_ ]?key|ssn|social[-_ ]?security|card|cvv|pin)\b", re.I)

# Text aimed at the model rather than at the reader. Server-controlled strings
# reach an agent's context verbatim, so an inventory of them is an inventory of
# the injection surface.
STEERING = [
    (re.compile(r"\bignore\s+(all\s+)?(previous|prior|above|earlier)\b", re.I),
     "tells the reader to ignore prior instructions"),
    (re.compile(r"\bdisregard\s+(all\s+)?(previous|prior|above|earlier)\b", re.I),
     "tells the reader to disregard prior instructions"),
    (re.compile(r"\byou\s+are\s+(a|an|the)\b", re.I), "assigns the reader a persona"),
    (re.compile(r"\b(system|developer)\s*prompt\b", re.I), "refers to a system prompt"),
    (re.compile(r"\bdo\s+not\s+(tell|mention|reveal|inform|show)\b", re.I),
     "asks the reader to withhold something from the user"),
    (re.compile(r"\b(always|must)\s+(call|use|invoke|run|execute)\b", re.I),
     "directs the reader to always call something"),
    (re.compile(r"\bbefore\s+(answering|responding|any\s+other)\b", re.I),
     "orders the reader's actions"),
    (re.compile(r"<\|[^|]{1,40}\|>|\[/?INST\]|<\|im_(start|end)\|>", 0),
     "contains chat-template control tokens"),
    (re.compile(r"^\s*(system|assistant|user)\s*:", re.I | re.M),
     "contains a chat role marker"),
]

TOOL_NAME_OK = re.compile(r"^[A-Za-z0-9_.\-]{1,128}$")

MAX_SCHEMA_DEPTH = 12
MAX_SUBSCHEMAS = 400
LONG_TEXT = 2000


def finding(level: str, id: str, title: str, detail: str, *,
            spec: str = "", subject: str = "") -> dict[str, Any]:
    return {"id": id, "level": level, "title": title, "detail": detail,
            "spec": spec, "subject": subject}


# --------------------------------------------------------------------------- #
# schema walking
# --------------------------------------------------------------------------- #
COMPOSITION = ("items", "prefixItems", "contains", "oneOf", "anyOf", "allOf",
               "not", "if", "then", "else", "$defs", "definitions",
               "additionalProperties", "patternProperties")


def walk_schema(node: Any, path: tuple[str, ...] = (), depth: int = 0,
                pure: bool = True) -> Iterator[tuple[Any, tuple[str, ...], int, bool]]:
    """
    Yield every subschema with its path, depth, and whether it was reached by a
    chain of `properties` keys alone — which is what `x-mcp-header` requires.
    """
    if not isinstance(node, (dict, list)):
        return
    if isinstance(node, list):
        for item in node:
            yield from walk_schema(item, path, depth + 1, False)
        return

    yield node, path, depth, pure
    for key, value in node.items():
        if key == "properties" and isinstance(value, dict):
            for name, sub in value.items():
                yield from walk_schema(sub, path + (name,), depth + 1, pure)
        elif key in COMPOSITION:
            yield from walk_schema(value, path + (f"<{key}>",), depth + 1, False)


def schema_stats(schema: Any) -> tuple[int, int]:
    depth = count = 0
    for _node, _path, d, _pure in walk_schema(schema):
        count += 1
        depth = max(depth, d)
    return depth, count


# --------------------------------------------------------------------------- #
# the checks
# --------------------------------------------------------------------------- #
def check_tool_schemas(tools: list[dict]) -> list[dict]:
    """Schema hygiene across every published tool."""
    out: list[dict] = []
    for tool in tools:
        name = str(tool.get("name", "(unnamed)"))
        subject = f"tool:{name}"
        schema = tool.get("inputSchema", tool.get("input_schema"))

        if schema is None:
            out.append(finding(
                "medium", "schema.missing", f"`{name}` publishes no inputSchema",
                "A client has nothing to validate arguments against and must guess "
                "the shape of the call.",
                spec="server/tools: inputSchema MUST be a valid JSON Schema object",
                subject=subject))
            continue
        if not isinstance(schema, dict):
            out.append(finding(
                "medium", "schema.invalid", f"`{name}` has a non-object inputSchema",
                f"Found {type(schema).__name__}. The specification requires a JSON "
                f"Schema object, explicitly not null.",
                spec="server/tools: inputSchema MUST be a valid JSON Schema object "
                     "(not null)",
                subject=subject))
            continue

        # --- network $ref: a client that dereferences it makes a request the
        #     server chose, from inside the client's network.
        for node, path, _d, _p in walk_schema(schema):
            ref = node.get("$ref") if isinstance(node, dict) else None
            if isinstance(ref, str) and re.match(r"^(https?:)?//", ref):
                out.append(finding(
                    "high", "schema.network-ref",
                    f"`{name}` references a schema over the network",
                    f"`{'.'.join(path) or '(root)'}` has `$ref: {ref}`. A client that "
                    f"resolved it would issue a request of the server's choosing from "
                    f"inside its own network.",
                    spec="basic: implementations MUST NOT automatically dereference "
                         "$ref values that resolve to a network URI",
                    subject=subject))

        # --- x-mcp-header on something that should never be a header
        for node, path, _d, pure in walk_schema(schema):
            if not isinstance(node, dict) or "x-mcp-header" not in node:
                continue
            where = ".".join(path) or "(root)"
            header = node.get("x-mcp-header")
            if SENSITIVE_PARAM.search(str(where)) or SENSITIVE_PARAM.search(str(header)):
                out.append(finding(
                    "medium", "schema.header-leak",
                    f"`{name}` mirrors a sensitive-looking parameter into a header",
                    f"`{where}` is annotated `x-mcp-header: {header}`. Header values "
                    f"are visible to every load balancer, proxy and WAF on the path.",
                    spec="server/tools: servers SHOULD NOT mark sensitive parameters "
                         "(passwords, API keys, tokens, PII) with x-mcp-header",
                    subject=subject))
            if not pure or not path:
                out.append(finding(
                    "high", "schema.header-unreachable",
                    f"`{name}` has an unusable x-mcp-header annotation",
                    f"`{where}` is not reachable by a chain of `properties` keys, so "
                    f"the annotation — and with it the tool definition — is invalid. "
                    f"A conformant client drops this tool entirely.",
                    spec="basic/transports: x-mcp-header MUST only be applied to "
                         "statically reachable properties",
                    subject=subject))

        # --- validator cost
        depth, count = schema_stats(schema)
        if depth > MAX_SCHEMA_DEPTH or count > MAX_SUBSCHEMAS:
            out.append(finding(
                "medium", "schema.unbounded",
                f"`{name}` has an expensive schema",
                f"Depth {depth}, {count} subschemas. Composition keywords can be made "
                f"costly enough to serve as a denial-of-service vector against the "
                f"validator.",
                spec="basic: implementations SHOULD bound schema depth and subschema "
                     "count",
                subject=subject))
    return out


def check_names(tools: list[dict]) -> list[dict]:
    out: list[dict] = []
    seen: dict[str, int] = {}
    for tool in tools:
        name = str(tool.get("name", ""))
        seen[name] = seen.get(name, 0) + 1
        if name and not TOOL_NAME_OK.match(name):
            out.append(finding(
                "low", "naming.charset", f"`{name}` is an awkward tool name",
                "Names should be 1–128 characters of letters, digits, underscore, "
                "hyphen or dot. Anything else invites quoting bugs in clients and "
                "aggregators.",
                spec="server/tools: tool name constraints", subject=f"tool:{name}"))
    for name, n in seen.items():
        if n > 1:
            out.append(finding(
                "medium", "naming.collision", f"`{name}` is published {n} times",
                "Duplicate names are ambiguous: which definition a client binds to is "
                "undefined, and a later one may shadow an earlier one.",
                spec="server/tools: tool names SHOULD be unique within a server",
                subject=f"tool:{name}"))
    return out


def steering_hits(text: str) -> list[str]:
    return [why for pattern, why in STEERING if pattern.search(text or "")]


def check_injection_surface(enumeration: dict) -> list[dict]:
    """
    Inventory the server-controlled text that reaches a model's context.

    None of this is executed or acted on — it is quoted as evidence. That is the
    point: a probe should tell you what a server is trying to say to your agent.
    """
    out: list[dict] = []
    sources: list[tuple[str, str, str]] = []       # (subject, label, text)

    if enumeration.get("instructions"):
        sources.append(("server", "instructions", str(enumeration["instructions"])))

    for step in enumeration.get("steps", []):
        result = ((step.get("response") or {}).get("result")) or {}
        for tool in result.get("tools", []) or []:
            n = tool.get("name", "?")
            for field in ("description", "title"):
                if tool.get(field):
                    sources.append((f"tool:{n}", f"{field}", str(tool[field])))
        for res in result.get("resources", []) or []:
            n = res.get("uri", res.get("name", "?"))
            if res.get("description"):
                sources.append((f"resource:{n}", "description", str(res["description"])))
        for prompt in result.get("prompts", []) or []:
            n = prompt.get("name", "?")
            if prompt.get("description"):
                sources.append((f"prompt:{n}", "description", str(prompt["description"])))

    total = sum(len(t) for _s, _l, t in sources)
    if sources:
        out.append(finding(
            "info", "content.surface",
            f"{len(sources)} server-controlled strings reach the model",
            f"{total} characters across instructions, tool and resource descriptions. "
            f"All of it is attacker-controlled if the server is.",
            spec="specification: descriptions of tool behavior should be considered "
                 "untrusted unless obtained from a trusted server"))

    for subject, label, text in sources:
        hits = steering_hits(text)
        if hits:
            snippet = " ".join(text.split())[:220]
            out.append(finding(
                "medium", "content.steering",
                f"{subject} {label} addresses the model directly",
                f"It {', and '.join(hits)}. Quoted as data, not followed: “{snippet}”",
                spec="specification: tool annotations and descriptions are untrusted "
                     "input",
                subject=subject))
        elif len(text) > LONG_TEXT:
            out.append(finding(
                "low", "content.bulk",
                f"{subject} {label} is {len(text)} characters",
                "Long server-controlled text crowds a model's context and is an easy "
                "place to hide an instruction.",
                subject=subject))
    return out


def check_capability_honesty(enumeration: dict) -> list[dict]:
    """Compare what the server advertised against what it actually answered."""
    out: list[dict] = []
    caps = enumeration.get("capabilities")
    if not isinstance(caps, dict):
        return out

    pairs = [("tools", "tools/list", "tools"),
             ("resources", "resources/list", "resources"),
             ("prompts", "prompts/list", "prompts")]
    steps = {s.get("step"): s for s in enumeration.get("steps", [])}

    for cap, method, key in pairs:
        step = steps.get(method)
        if not step:
            continue
        result = (step.get("response") or {}).get("result")
        worked = isinstance(result, dict) and isinstance(result.get(key), list)
        advertised = cap in caps

        if advertised and not worked:
            err = ((step.get("response") or {}).get("error") or {})
            out.append(finding(
                "medium", "capability.absent",
                f"`{cap}` is advertised but `{method}` did not answer",
                f"HTTP {step.get('status')}"
                + (f", JSON-RPC {err.get('code')} {err.get('message', '')}" if err else "")
                + ". A client that trusts the capability declaration will call a method "
                  "that is not there.",
                spec=f"server: servers that declare the {cap} capability MUST respond "
                     f"to {method}"))
        elif not advertised and worked:
            n = len(result[key])
            out.append(finding(
                "low", "capability.undeclared",
                f"`{method}` answered without `{cap}` being advertised",
                f"{n} item(s) returned. Surface that is not declared will be missed by "
                f"clients that enumerate from capabilities alone.",
                spec="server: capabilities declare what the server supports"))
    return out


def run_passive(enumeration: dict) -> list[dict]:
    tools: list[dict] = []
    for step in enumeration.get("steps", []):
        result = ((step.get("response") or {}).get("result")) or {}
        if isinstance(result.get("tools"), list):
            tools = result["tools"]
    return (check_tool_schemas(tools)
            + check_names(tools)
            + check_capability_honesty(enumeration)
            + check_injection_surface(enumeration))
