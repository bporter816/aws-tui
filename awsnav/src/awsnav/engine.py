"""Graph operations over the spec: list a type, follow a relation, fetch a
facet. Pure data in, data out; the UI only ever calls these (off the UI thread).

Every operation on an item takes `ctx`: the parameters of the query that
produced the item. That's how an S3 object knows its bucket."""

from __future__ import annotations

import base64
import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from . import expr
from .invoker import Invoker
from .spec import Document, Panel, Registry, Relation, ResourceType


@dataclass
class Target:
    """A concrete query: list `rtype` with `params`, then keep items matching
    `match`. `params` doubles as the context (`$ctx`) for the items it yields."""

    rtype: ResourceType
    params: dict = field(default_factory=dict)
    match: dict = field(default_factory=dict)


@dataclass
class DocText:
    text: str
    filename: str | None = None  # for syntax highlighting
    note: str | None = None  # e.g. "showing first 1 MiB of 3.2 MiB"
    binary: bool = False


@dataclass
class PanelValue:
    label: str
    value: str
    error: bool = False


class Engine:
    def __init__(self, registry: Registry, invoker: Invoker) -> None:
        self.registry = registry
        self.invoker = invoker

    def roots(self) -> list[tuple[str, list[ResourceType]]]:
        return [
            (svc.title, [rt for rt in svc.types.values() if rt.root])
            for svc in sorted(self.registry.services.values(), key=lambda s: s.title)
        ]

    def fetch(self, target: Target, *, refresh: bool = False) -> list[dict]:
        items = self.invoker.run(target.rtype.list, target.params, refresh=refresh)
        for path, wanted in target.match.items():
            items = [i for i in items if expr.matches(expr.search(path, i), wanted)]
        return items

    def follow(self, rel: Relation, item: dict, ctx: dict | None = None) -> Target:
        src = self.registry.get(rel.source)
        item_id = src.item_id(item)
        params = expr.resolve(rel.params, item, item_id, ctx) if rel.params else {}
        match = expr.resolve(rel.match, item, item_id, ctx) if rel.match else {}
        if params is expr.UNRESOLVED or match is expr.UNRESOLVED:
            raise ValueError(f"{rel.name}: nothing to follow from this item")
        return Target(self.registry.get(rel.target), params, match)

    def lookup(self, value: str) -> Target | None:
        found = self.registry.lookup(value.strip())
        return Target(*found) if found else None

    def tags(self, rtype: ResourceType, item: dict, ctx: dict | None = None, *, refresh: bool = False) -> list[tuple[str, str]]:
        if rtype.tags is None:
            return []
        if rtype.tags.inline:
            raw = expr.search(rtype.tags.inline, item)
        else:
            q = rtype.tags.query
            params = expr.resolve(q.params, item, rtype.item_id(item), ctx)
            if params is expr.UNRESOLVED:
                return []
            raw = self.invoker.run(q, params, refresh=refresh)
        if isinstance(raw, dict):  # Lambda, API Gateway, ...: {"key": "value"}
            return sorted((str(k), str(v)) for k, v in raw.items())
        return sorted((t.get("Key", ""), t.get("Value", "")) for t in raw or [])

    def document(self, rtype: ResourceType, doc: Document, item: dict, ctx: dict | None = None, *,
                 refresh: bool = False) -> DocText:
        filename = expr.fmt(expr.search(doc.filename, item)) if doc.filename else None
        note = None
        if doc.query is None:
            value = expr.search(doc.path, item)
        else:
            params = expr.resolve(doc.query.params, item, rtype.item_id(item), ctx)
            if params is expr.UNRESOLVED:
                return DocText("", filename)
            if doc.range:
                params = {**params, "Range": f"bytes=0-{doc.range - 1}"}
            response = self.invoker.run(doc.query, params, refresh=refresh)
            value = expr.search(doc.path, response) if response is not None else None
            if doc.range and response:
                note = _truncation_note(response.get("ContentRange"), doc.range)
        if value is None:
            return DocText("", filename, note)
        if doc.decode == "base64":
            value = base64.b64decode(value)
        if isinstance(value, bytes):
            text = _decode(value)
            if text is None:
                return DocText(_hexdump(value), filename, note, binary=True)
            value = text
        if doc.format == "json":
            try:
                value = json.dumps(json.loads(value) if isinstance(value, str) else value, indent=2, default=str)
            except ValueError:
                pass
        if not isinstance(value, str):
            value = json.dumps(value, indent=2, default=str)
        return DocText(value, filename, note)

    def panel(self, rtype: ResourceType, panel: Panel, item: dict, ctx: dict | None = None, *,
              refresh: bool = False) -> list[PanelValue]:
        item_id = rtype.item_id(item)
        # Group rows by call so each distinct call runs once, and run calls concurrently.
        calls: dict[str, tuple[Any, dict]] = {}
        row_calls: list[str | None] = []
        for row in panel.rows:
            params = expr.resolve(row.query.params, item, item_id, ctx)
            if params is expr.UNRESOLVED:
                row_calls.append(None)
                continue
            key = json.dumps([row.query.service, row.query.op, params], sort_keys=True, default=str)
            calls.setdefault(key, (row.query, params))
            row_calls.append(key)

        def run(q_params):
            q, params = q_params
            try:
                return self.invoker.run(q, params, refresh=refresh), None
            except ClientError as e:
                return None, e.response.get("Error", {}).get("Code", "Error")
            except BotoCoreError as e:
                return None, type(e).__name__

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = dict(zip(calls, pool.map(run, calls.values())))

        out: list[PanelValue] = []
        for row, key in zip(panel.rows, row_calls):
            if key is None:
                continue
            response, error = results[key]
            if error:
                out.append(PanelValue(row.label, error, error=True))
                continue
            value = expr.search(row.path, response) if response is not None else None
            if isinstance(value, dict) and value:
                out.extend(PanelValue(f"{row.label} › {k}", expr.fmt(v)) for k, v in value.items())
            else:
                out.append(PanelValue(row.label, expr.fmt(value) if value not in (None, "", []) else row.default))
        return out


def _truncation_note(content_range: str | None, limit: int) -> str | None:
    m = re.match(r"bytes \d+-\d+/(\d+)", content_range or "")
    if m and int(m.group(1)) > limit:
        size = expr.search("human_size(@)", int(m.group(1)))
        return f"Showing the first {expr.search('human_size(@)', limit)} of {size}"
    return None


def _decode(data: bytes) -> str | None:
    if b"\x00" in data[:8192]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as e:
        # A byte range can cut a multi-byte character in half at the end.
        if e.start >= len(data) - 3:
            return data[: e.start].decode("utf-8")
        return None


def _hexdump(data: bytes, limit: int = 1024) -> str:
    lines = []
    for off in range(0, min(len(data), limit), 16):
        chunk = data[off:off + 16]
        hexes = " ".join(f"{b:02x}" for b in chunk)
        text = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"{off:08x}  {hexes:<47}  {text}")
    if len(data) > limit:
        lines.append(f"… {len(data) - limit} more bytes")
    return "\n".join(lines)
