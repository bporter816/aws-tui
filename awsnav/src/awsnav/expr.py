"""JMESPath evaluation, custom functions, parameter templates, and cell formatting."""

from __future__ import annotations

import base64
import datetime as _dt
import json
from functools import lru_cache
from typing import Any

import jmespath
from jmespath import functions


class _Functions(functions.Functions):
    @functions.signature({"types": ["string", "null"]})
    def _func_title(self, s):
        if s is None:
            return None
        return " ".join(w.capitalize() for w in s.replace("_", " ").replace("-", " ").split())

    @functions.signature({"types": ["string", "null"]})
    def _func_basename(self, path):
        """Last segment of a '/'-delimited key, keeping a trailing '/' for folders."""
        if path is None:
            return None
        trimmed = path.rstrip("/")
        return trimmed.rsplit("/", 1)[-1] + ("/" if path.endswith("/") else "")

    @functions.signature({"types": ["number", "null"]})
    def _func_human_size(self, n):
        if n is None:
            return None
        for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
            if abs(n) < 1024 or unit == "TiB":
                return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
            n /= 1024

    @functions.signature({"types": ["number", "null"]})
    def _func_epoch_ms(self, ms):
        """Epoch milliseconds (CloudWatch Logs) -> local 'YYYY-MM-DD HH:MM:SS'."""
        if ms is None:
            return None
        return _dt.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S")

    @functions.signature({"types": ["array", "null"]})
    def _func_lines(self, items):
        """Join log messages into text, one per line (some end in a newline, some don't)."""
        if items is None:
            return None
        return "\n".join(str(m).rstrip("\n") for m in items)

    @functions.signature({"types": ["string", "null"]}, {"types": ["string"]})
    def _func_split(self, s, sep):
        """'web:3' -> ['web', '3'] (e.g. a task definition's family and revision)."""
        return None if s is None else s.split(sep)

    @functions.signature({"types": ["object", "null"]})
    def _func_unmarshal(self, item):
        """DynamoDB attribute values -> plain JSON: {"n": {"N": "3"}} -> {"n": 3}."""
        if item is None:
            return None
        return {k: _ddb_value(v) for k, v in item.items()}

    @functions.signature({"types": ["array", "null"]}, {"types": ["string"]})
    def _func_tag(self, tags, key):
        for t in tags or []:
            if isinstance(t, dict) and t.get("Key") == key:
                return t.get("Value")
        return None


def _ddb_number(n: str) -> int | float:
    try:
        return int(n)
    except ValueError:
        return float(n)


def _ddb_bytes(b: Any) -> str:
    return base64.b64encode(b).decode() if isinstance(b, (bytes, bytearray)) else str(b)


def _ddb_value(v: Any) -> Any:
    if not isinstance(v, dict) or len(v) != 1:
        return v
    (kind, x), = v.items()
    if kind == "S":
        return x
    if kind == "N":
        return _ddb_number(x)
    if kind in ("BOOL", "NULL"):
        return x if kind == "BOOL" else None
    if kind == "B":
        return _ddb_bytes(x)
    if kind == "L":
        return [_ddb_value(e) for e in x]
    if kind == "M":
        return {k: _ddb_value(e) for k, e in x.items()}
    if kind == "SS":
        return sorted(x)
    if kind == "NS":
        return sorted(_ddb_number(n) for n in x)
    if kind == "BS":
        return sorted(_ddb_bytes(b) for b in x)
    return v


_OPTIONS = jmespath.Options(custom_functions=_Functions())

# Names of the custom functions, so the spec checker can recognise them.
CUSTOM_FUNCTIONS = {"title", "tag", "basename", "human_size", "epoch_ms", "lines", "split", "unmarshal"}


@lru_cache(maxsize=None)
def compile_expr(expr: str):
    return jmespath.compile(expr)


def search(expr: str, data: Any) -> Any:
    return compile_expr(expr).search(data, options=_OPTIONS)


class _Unresolved:
    """Sentinel: a template referenced a value the source item doesn't have."""

    def __repr__(self) -> str:
        return "UNRESOLVED"

    def __bool__(self) -> bool:
        return False


UNRESOLVED = _Unresolved()


def is_ref(value: Any) -> bool:
    return isinstance(value, str) and (value == "$id" or value.startswith(("$.", "$ctx.")))


def parse_ref(value: str) -> tuple[str, str | None]:
    """Split a reference into (namespace, JMESPath): ("id", None), ("item", expr) or ("ctx", expr)."""
    if value == "$id":
        return "id", None
    if value.startswith("$ctx."):
        return "ctx", value[5:]
    return "item", value[2:]


def resolve(template: Any, item: dict | None, item_id: Any = None, ctx: dict | None = None) -> Any:
    """Fill a parameter template from a source item.

    - "$id"      -> the item's identity (or the looked-up id)
    - "$.expr"   -> JMESPath over the item
    - "$ctx.expr" -> JMESPath over the context: the parameters of the query that
      produced the item (e.g. the Bucket an S3 object was listed from), or the
      named groups of a lookup pattern
    - lists: elements resolved, None dropped, nested lists from refs flattened;
      an empty result is UNRESOLVED (an empty ID list usually means "list everything")
    - dicts: values resolved; any UNRESOLVED value poisons the dict, except
      for keys ending in "?" (optional), which are just left out
    A top-level reference that yields None, "" or [] is UNRESOLVED.
    """
    if is_ref(template):
        ns, path = parse_ref(template)
        if ns == "id":
            value = item_id
        else:
            value = search(path, item if ns == "item" else (ctx or {}))
        if value is None or value == [] or value == "":
            return UNRESOLVED
        return value
    if isinstance(template, list):
        out = []
        for el in template:
            value = resolve(el, item, item_id, ctx)
            if value is UNRESOLVED:
                continue
            for v in value if is_ref(el) and isinstance(value, list) else [value]:
                # drop nulls and duplicates (APIs reject repeated IDs)
                if v is not None and v not in out:
                    out.append(v)
        return out if out else UNRESOLVED
    if isinstance(template, dict):
        out = {}
        for k, v in template.items():
            value = resolve(v, item, item_id, ctx)
            optional = k.endswith("?")
            if value is UNRESOLVED:
                if optional:
                    continue
                return UNRESOLVED
            out[k.rstrip("?")] = value
        return out
    return template


def matches(target_value: Any, wanted: Any) -> bool:
    """Client-side join: equality, or overlap when either side is a list."""
    have = target_value if isinstance(target_value, list) else [target_value]
    want = wanted if isinstance(wanted, list) else [wanted]
    return any(w in have for w in want if w is not None)


def fmt(value: Any) -> str:
    """Render a value for a table cell."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, _dt.datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, list):
        return ", ".join(fmt(v) for v in value)
    if isinstance(value, dict):
        return json.dumps(value, default=str, separators=(",", ":"))
    return str(value).rstrip("\n")
