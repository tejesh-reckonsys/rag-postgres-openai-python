"""Runner checks the createx-observe conformance suite cannot express (see DEMO.md, section 3).

Each function takes captured ``ReadableSpan`` lists and returns a list of failure reasons (empty = pass).
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Callable, Iterable, Optional, Sequence

from createx_observe.conformance import contract as c
from opentelemetry.trace import StatusCode

Span = object  # ReadableSpan


def kind(s) -> Optional[str]:
    a = s.attributes or {}
    return a.get(c.SPAN_KIND) or c.OPERATION_TO_KIND.get(a.get(c.OPERATION_NAME))


def attr(s, key, default=None):
    return (s.attributes or {}).get(key, default)


def ms(s) -> float:
    return (s.end_time - s.start_time) / 1e6


def is_error(s) -> bool:
    return bool(s.status and s.status.status_code == StatusCode.ERROR)


def sid(s) -> int:
    return s.get_span_context().span_id


def root_of(spans) -> object:
    ids = {sid(s) for s in spans}
    roots = [s for s in spans if s.parent is None or s.parent.span_id not in ids]
    return sorted(roots, key=lambda s: s.start_time)[0]


def children(spans) -> dict:
    out = defaultdict(list)
    for s in spans:
        if s.parent is not None:
            out[s.parent.span_id].append(s)
    return out


def ancestors(s, by_id) -> Iterable:
    p = s.parent
    while p is not None and p.span_id in by_id:
        a = by_id[p.span_id]
        yield a
        p = a.parent


def is_sql(s) -> bool:
    return attr(s, "db.system") is not None


def sql_text(s) -> str:
    return str(attr(s, "db.statement", "") or "")


def select(spans, *, kind_=None, name=None, pred: Optional[Callable] = None) -> list:
    return [
        s
        for s in spans
        if (kind_ is None or kind(s) == kind_)
        and (name is None or name in s.name)
        and (pred is None or pred(s))
    ]


def answer_llms(spans) -> list:
    """LLM spans whose parent is the Answerer agent."""
    by_id = {sid(s): s for s in spans}
    return [
        s for s in spans if kind(s) == "LLM" and s.parent is not None and "Answerer" in by_id.get(s.parent.span_id, s).name
    ]


def find_failures_deepest(spans) -> list:
    """ERROR spans without an ERROR child: where the failure started."""
    kids = children(spans)
    return [s for s in spans if is_error(s) and not any(is_error(k) for k in kids.get(sid(s), []))]


# --- checks -------------------------------------------------------------------------------------------------


def root_cause(
    spans,
    *,
    kind_: Optional[str] = None,
    name: Optional[str] = None,
    category: Optional[str] = None,
    error_type: Optional[str] = None,
    under: Optional[str] = None,
) -> list[str]:
    """The deepest ERROR span is the expected one (what a human finds when reading the tree bottom-up)."""
    leaves = find_failures_deepest(spans)
    if not leaves:
        return ["no ERROR span in the trace"]
    by_id = {sid(s): s for s in spans}
    reasons = []
    ok = False
    for leaf in leaves:
        if kind_ and kind(leaf) != kind_ and not (kind_ == "SQL" and is_sql(leaf)):
            continue
        if name and name not in leaf.name:
            continue
        if category and attr(leaf, c.ERROR_CATEGORY) != category:
            continue
        if error_type and error_type not in str(attr(leaf, c.ERROR_TYPE, "")):
            continue
        if under and not any(under in a.name for a in ancestors(leaf, by_id)):
            continue
        ok = True
    if not ok:
        got = [(l.name, kind(l), attr(l, c.ERROR_CATEGORY), attr(l, c.ERROR_TYPE)) for l in leaves]
        reasons.append(
            f"root cause: expected deepest ERROR span kind={kind_} name~{name} category={category} "
            f"error.type~{error_type}, got {got}"
        )
    return reasons


def error_chain(spans, leaf_name: str) -> list[str]:
    """Names from the root cause up to the root, all ERROR (shows how the failure travelled)."""
    by_id = {sid(s): s for s in spans}
    leaf = next((s for s in spans if leaf_name in s.name and is_error(s)), None)
    if leaf is None:
        return []
    return [leaf.name] + [a.name for a in ancestors(leaf, by_id) if is_error(a)]


def latency_share(spans, selected: Sequence, min_share: float, label: str) -> list[str]:
    root = root_of(spans)
    total = ms(root)
    got = sum(ms(s) for s in selected)
    if not selected:
        return [f"latency_share: no {label} span found"]
    share = got / total if total else 0
    return [] if share >= min_share else [f"latency_share: {label} is {share:.0%} of the request ({got:.0f}/{total:.0f} ms), expected >= {min_share:.0%}"]


def min_duration(selected: Sequence, min_ms: float, label: str) -> list[str]:
    if not selected:
        return [f"{label}: span not found"]
    slow = max(ms(s) for s in selected)
    return [] if slow >= min_ms else [f"{label}: longest is {slow:.0f} ms, expected >= {min_ms:.0f} ms"]


def input_tokens(spans) -> list[int]:
    return [int(attr(s, "gen_ai.usage.input_tokens", 0) or 0) for s in answer_llms(spans)]


def token_growth(runs: Sequence[Sequence], min_ratio: float = 1.0) -> list[str]:
    """Answerer input tokens of the last run must exceed the first (history grows the prompt)."""
    tokens = [sum(input_tokens(r)) for r in runs]
    if 0 in tokens:
        return [f"token_growth: no Answerer input tokens in some run: {tokens}"]
    return [] if tokens[-1] > tokens[0] * min_ratio else [f"token_growth: Answerer input tokens per turn {tokens}, last is not > first x{min_ratio}"]


def no_raw_values(spans, values: Sequence[str]) -> list[str]:
    """Independent of FT-05: none of ``values`` appears in any string of any span (names, attributes, events)."""
    reasons = []

    def strings(v):
        if isinstance(v, str):
            yield v
        elif isinstance(v, (list, tuple)):
            for x in v:
                yield from strings(x)
        elif isinstance(v, dict):
            for k, x in v.items():
                yield str(k)
                yield from strings(x)
        elif v is not None:
            yield str(v)

    for s in spans:
        texts = [("name", s.name), ("status", s.status.description or "")]
        texts += [(f"attr {k}", t) for k, v in (s.attributes or {}).items() for t in strings(v)]
        for e in s.events:
            texts += [(f"event {e.name} {k}", t) for k, v in (e.attributes or {}).items() for t in strings(v)]
        for where, text in texts:
            for raw in values:
                if raw in text or raw in text.replace("\\u0040", "@"):
                    reasons.append(f"no_raw_values: {raw!r} in {s.name} / {where}")
    return reasons[:10]


def exception_events(spans) -> list[tuple[str, str]]:
    out = []
    for s in spans:
        for e in s.events:
            if e.name == "exception":
                out.append((s.name, "\n".join(str(v) for v in (e.attributes or {}).values())))
    return out


def vector_in_exceptions(spans) -> list[str]:
    """Notes (not failures): exception events that carry an embedding vector literal."""
    notes = []
    for name, text in exception_events(spans):
        floats = re.findall(r"-?\d\.\d+e[-+]\d+|-?0\.\d{4,}", text)
        if len(floats) >= 20:
            notes.append(f"{name}: exception event has {len(text)} chars incl. {len(floats)} embedding values")
    return notes


def content_keys_present(spans) -> list[str]:
    return [f"content attribute {k} on {s.name}" for s in spans for k in (s.attributes or {}) if c.is_content_key(k)][:5]


def http_status(spans, expected: int, max_spans: int = 1) -> list[str]:
    root = root_of(spans)
    reasons = []
    got = attr(root, "http.status_code") or attr(root, "http.response.status_code")
    if got != expected:
        reasons.append(f"http_status: root status {got}, expected {expected}")
    if is_error(root):
        reasons.append("http_status: root is ERROR; a client error must not mark the server span failed")
    if len(spans) > max_spans:
        reasons.append(f"http_status: {len(spans)} spans, expected at most {max_spans}")
    bad = [s.name for s in spans if kind(s) in ("LLM", "EMBEDDING", "RETRIEVER", "TOOL", "AGENT")]
    if bad:
        reasons.append(f"http_status: GenAI spans on a rejected request: {bad}")
    return reasons


def tool_filters_consistent(spans, *, column: str = "price", op: str = "<", limit: float) -> list[str]:
    """TOOL arguments, retriever filter attribute and tool result agree; every result price satisfies the filter."""
    import json

    reasons = []
    tools = select(spans, kind_="TOOL")
    rets = select(spans, kind_="RETRIEVER")
    if not tools or not rets:
        return ["tool_filters: no TOOL or RETRIEVER span"]
    args = json.loads(attr(tools[0], "gen_ai.tool.call.arguments", "{}"))
    pf = args.get("price_filter")
    if not pf:
        return [f"tool_filters: the model sent no price filter (arguments {args})"]
    filt = str(attr(rets[0], "app.retrieval.filters", ""))
    if f"{pf['column']} {pf['comparison_operator']} {pf['value']}" not in filt:
        reasons.append(f"tool_filters: retriever filters {filt!r} differ from tool arguments {pf}")
    result = json.loads(attr(tools[0], "gen_ai.tool.call.result", "[]"))
    ops = {"<": lambda a, b: a < b, "<=": lambda a, b: a <= b}
    bound = float(pf["value"])
    if pf["comparison_operator"] not in ops:
        reasons.append(f"tool_filters: unexpected operator {pf['comparison_operator']}")
    else:
        bad = [r for r in result if not ops[pf["comparison_operator"]](float(r["price"]), bound)]
        if bad:
            reasons.append(f"tool_filters: results violate the filter: {bad}")
    if limit is not None and abs(bound - limit) > 1e-6:
        reasons.append(f"tool_filters: filter value {bound}, user asked {limit}")
    if not result:
        reasons.append("tool_filters: the filtered search returned nothing")
    return reasons


_PLACEHOLDER = re.compile(r"""['"](price_filter|brand_filter)['"]:\s*(['"])""")


def raw_placeholder_args(spans) -> tuple[list[str], list[str]]:
    """(placeholders seen on the Searcher LLM output, reasons). Reasons are empty when the quirk shows up and was handled."""
    llms = [s for s in spans if kind(s) == "LLM"]
    seen = []
    for s in llms:
        text = str(attr(s, "gen_ai.output.messages", ""))
        seen += [m.group(1) for m in _PLACEHOLDER.finditer(text)]
    if not seen:
        return [], ["raw_tool_args: the model did not send a placeholder string this time"]
    import json

    tools = select(spans, kind_="TOOL")
    reasons = []
    if tools:
        args = json.loads(attr(tools[0], "gen_ai.tool.call.arguments", "{}"))
        for name in seen:
            if args.get(name) is not None:
                reasons.append(f"raw_tool_args: {name} was a placeholder string but the TOOL span shows {args.get(name)}")
    else:
        reasons.append("raw_tool_args: no TOOL span")
    return seen, reasons


def sql_selects(spans) -> list:
    """The per-item fetches: SELECT ... FROM items WHERE items.id = ..."""
    return [s for s in spans if is_sql(s) and sql_text(s).lstrip().upper().startswith("SELECT") and "WHERE items.id" in sql_text(s)]


def ordering_stream(spans) -> list[str]:
    """Streaming: the Answerer span ends after retrieval, the root has an answer."""
    reasons = []
    ret = select(spans, kind_="RETRIEVER")
    ans = [s for s in spans if kind(s) == "AGENT" and "Answerer" in s.name]
    root = root_of(spans)
    if not ret or not ans:
        return ["ordering: missing RETRIEVER or Answerer span"]
    if ans[0].start_time < ret[0].end_time:
        reasons.append("ordering: Answerer started before retrieval ended")
    if ans[0].end_time > root.end_time + 50_000_000:
        reasons.append("ordering: Answerer ends after the root span")
    if not str(attr(root, "output.value", "")).strip():
        reasons.append("ordering: root span has no output.value (streamed answer missing)")
    return reasons
