"""Resource-graph spec: YAML files describing resource types and how they connect.

Each spec file is one AWS service (a boto3 client name). A resource type is a
"virtual table": how to list it, how to identify an item, what columns to
show, and its relations. A relation is a query on another type whose
parameters are filled from the selected item; that one idea covers children,
forward references and reverse references.

Templates can read three things: `$.expr` (the item), `$id` (its identity) and
`$ctx.expr` (the parameters of the query the item came from, e.g. the Bucket
an S3 object was listed from).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import expr

RESERVED_KEYS = {"enter", "escape", "slash", "/", "r", "g", "t", "q", "colon", ":", "d", "y", "h", "j", "k", "l"}


class SpecError(Exception):
    pass


@dataclass
class Query:
    """An API call: operation name (API casing), parameter template, and an
    optional JMESPath picking the items (or value) out of the response.
    `empty_on` lists error codes that mean "nothing configured" rather than a
    failure (S3's NoSuchBucketPolicy, NoSuchTagSet, ...)."""

    service: str
    op: str
    params: dict = field(default_factory=dict)
    items: str | None = None
    empty_on: tuple[str, ...] = ()
    describe: "Describe | None" = None
    # Stop paginating once this many items are listed (DynamoDB Scan would
    # otherwise read the whole table).
    max_items: int | None = None


@dataclass
class Describe:
    """A second step for list operations that return bare IDs (ECS's
    ListServices, ListTasks, ...): the listed IDs go, `batch` at a time, into
    the `ids` parameter of `query`, whose items become the rows. `query.params`
    are templates over `$ctx`, the parameters of the list call."""

    query: Query
    ids: str
    batch: int = 100


@dataclass
class Relation:
    name: str
    source: str  # qualified type name
    target: str  # qualified type name
    key: str | None = None
    params: dict = field(default_factory=dict)
    # Client-side join for APIs without a usable filter: {target_expr: template}
    match: dict = field(default_factory=dict)
    when: str | None = None  # JMESPath predicate on the source item
    # "both": breadcrumb gets "<item> › <relation>"; "item": just "<item>"
    # (for drilling into the same type, like S3 folders)
    crumb: str = "both"

    def available(self, item: dict, item_id: Any, ctx: dict | None = None) -> bool:
        if self.when and not expr.search(self.when, item):
            return False
        for tmpl in (self.params, self.match):
            if tmpl and expr.resolve(tmpl, item, item_id, ctx) is expr.UNRESOLVED:
                return False
        return True


@dataclass
class Document:
    name: str
    key: str | None
    query: Query | None  # None => taken from the item itself via `path`
    path: str
    decode: str | None = None  # "base64"
    format: str = "text"  # "json" | "text" | "auto" (guess from `filename`)
    filename: str | None = None  # JMESPath on the item, for syntax highlighting
    range: int | None = None  # fetch at most this many bytes (S3 GetObject)
    when: str | None = None

    def available(self, item: dict, item_id: Any, ctx: dict | None = None) -> bool:
        if self.when and not expr.search(self.when, item):
            return False
        return self.query is None or expr.resolve(self.query.params, item, item_id, ctx) is not expr.UNRESOLVED


@dataclass
class PanelRow:
    label: str
    query: Query
    path: str
    default: str = ""


@dataclass
class Panel:
    """A key/value view assembled from several calls (e.g. S3 bucket settings:
    one GetBucket* call per row). Rows sharing a call are fetched once; a row
    whose call fails shows the error code instead of failing the screen."""

    name: str
    key: str | None
    rows: list[PanelRow]
    when: str | None = None

    def available(self, item: dict, item_id: Any, ctx: dict | None = None) -> bool:
        return not self.when or bool(expr.search(self.when, item))


@dataclass
class Tags:
    inline: str | None = None  # JMESPath on the item
    query: Query | None = None  # or a separate call

    def available(self, item: dict, item_id: Any, ctx: dict | None = None) -> bool:
        return self.inline is not None or expr.resolve(self.query.params, item, item_id, ctx) is not expr.UNRESOLVED


@dataclass
class Lookup:
    pattern: re.Pattern
    params: dict
    match: dict = field(default_factory=dict)


@dataclass
class ResourceType:
    service: str
    name: str
    title: str
    id: str
    label: str
    list: Query
    root: bool
    columns: dict[str, str]
    relations: list[Relation] = field(default_factory=list)
    documents: list[Document] = field(default_factory=list)
    panels: list[Panel] = field(default_factory=list)
    tags: Tags | None = None
    lookup: Lookup | None = None
    enter: str | None = None  # relation/document/panel to open on Enter (when available), else detail

    @property
    def qname(self) -> str:
        return f"{self.service}.{self.name}"

    def item_id(self, item: dict) -> Any:
        return expr.search(self.id, item)

    def item_label(self, item: dict) -> str:
        return expr.fmt(expr.search(self.label, item)) or expr.fmt(self.item_id(item))

    def row(self, item: dict) -> list[str]:
        return [expr.fmt(expr.search(e, item)) for e in self.columns.values()]

    def relation(self, name: str) -> Relation:
        return next(r for r in self.relations if r.name == name)


@dataclass
class Service:
    name: str
    title: str
    types: dict[str, ResourceType]


class Registry:
    def __init__(self) -> None:
        self.services: dict[str, Service] = {}
        self.types: dict[str, ResourceType] = {}

    @classmethod
    def load(cls, directory: Path | None = None) -> "Registry":
        directory = directory or Path(__file__).parent / "specs"
        reg = cls()
        for path in sorted(directory.glob("*.yaml")):
            reg._load_file(path)
        reg._link()
        return reg

    def get(self, qname: str) -> ResourceType:
        return self.types[qname]

    def lookup(self, value: str) -> tuple[ResourceType, dict, dict] | None:
        """Find the type an ID/ARN/URI belongs to. Returns the type, the list
        params that fetch it, and a client-side match. Named regex groups are
        available to the templates as `$ctx.<group>`."""
        for rt in self.types.values():
            if rt.lookup and (m := rt.lookup.pattern.search(value)):
                ctx = {k: v for k, v in m.groupdict().items() if v}
                params = expr.resolve(rt.lookup.params, None, value, ctx)
                match = expr.resolve(rt.lookup.match, None, value, ctx) if rt.lookup.match else {}
                if params is expr.UNRESOLVED or match is expr.UNRESOLVED:
                    continue
                return rt, params, match
        return None

    # -- loading -----------------------------------------------------------

    def _load_file(self, path: Path) -> None:
        doc = yaml.safe_load(path.read_text())
        where = path.name
        svc_name = _req(doc, "service", where)
        default_tags = doc.get("tags")
        types: dict[str, ResourceType] = {}
        for name, raw in (_req(doc, "resources", where) or {}).items():
            types[name] = self._parse_type(svc_name, name, raw, default_tags, f"{where}:{name}")
        svc = Service(svc_name, doc.get("title", svc_name), types)
        self.services[svc_name] = svc
        for rt in types.values():
            self.types[rt.qname] = rt

    def _parse_type(self, svc: str, name: str, raw: dict, default_tags: Any, where: str) -> ResourceType:
        id_expr = _req(raw, "id", where)
        rt = ResourceType(
            service=svc,
            name=name,
            title=raw.get("title", name),
            id=id_expr,
            label=raw.get("label", id_expr),
            list=_query(svc, _req(raw, "list", where), where, items_required=True),
            root=raw.get("root", True),
            columns=_req(raw, "columns", where),
            enter=raw.get("enter"),
        )
        for rname, r in (raw.get("relations") or {}).items():
            if "to" not in r:
                raise SpecError(f"{where}: relation {rname!r} needs 'to'")
            crumb = r.get("crumb", "both")
            if crumb not in ("both", "item"):
                raise SpecError(f"{where}: relation {rname!r}: crumb must be 'both' or 'item'")
            rt.relations.append(
                Relation(
                    name=rname,
                    source=rt.qname,
                    target=r["to"] if "." in r["to"] else f"{svc}.{r['to']}",
                    key=_key(r.get("key")),
                    params=r.get("params", {}),
                    match=r.get("match", {}),
                    when=r.get("when"),
                    crumb=crumb,
                )
            )
        for dname, d in (raw.get("documents") or {}).items():
            query = _query(svc, d, f"{where}:{dname}") if "op" in d else None
            rt.documents.append(
                Document(
                    dname,
                    _key(d.get("key")),
                    query,
                    _req(d, "path", where),
                    d.get("decode"),
                    d.get("format", "text"),
                    d.get("filename"),
                    d.get("range"),
                    d.get("when"),
                )
            )
        for pname, p in (raw.get("panels") or {}).items():
            pw = f"{where}:{pname}"
            # Panel-level `op`, `params` and `empty_on` are defaults for every row.
            shared = p.get("params", {})
            defaults = {k: p[k] for k in ("op", "empty_on", "service") if k in p}
            rows = []
            for label, row in _req(p, "rows", pw).items():
                row = {**defaults, **row, "params": {**shared, **row.get("params", {})}}
                rows.append(PanelRow(label, _query(svc, row, f"{pw}:{label}"), _req(row, "path", pw), str(row.get("default", ""))))
            rt.panels.append(Panel(pname, _key(p.get("key")), rows, p.get("when")))
        tags = raw.get("tags", False)
        if tags is True:
            if not default_tags:
                raise SpecError(f"{where}: tags: true but service has no default tags")
            tags = default_tags
        if tags:
            if "inline" in tags:
                rt.tags = Tags(inline=tags["inline"])
            else:
                rt.tags = Tags(query=_query(svc, tags, f"{where}:tags", items_required=True))
        if lk := raw.get("lookup"):
            rt.lookup = Lookup(re.compile(_req(lk, "pattern", where)), _req(lk, "params", where), lk.get("match", {}))
        return rt

    def _link(self) -> None:
        for rt in self.types.values():
            keys: dict[str, str] = {}
            for rel in rt.relations:
                if rel.target not in self.types:
                    raise SpecError(f"{rt.qname}: relation {rel.name!r} targets unknown type {rel.target!r}")
                if not rel.params and not rel.match:
                    raise SpecError(f"{rt.qname}: relation {rel.name!r} needs params or match")
            facets = {r.name for r in rt.relations} | {d.name for d in rt.documents} | {p.name for p in rt.panels}
            if rt.enter and rt.enter not in facets:
                raise SpecError(f"{rt.qname}: enter names unknown relation/document/panel {rt.enter!r}")
            owners = [(r.key, r.name) for r in rt.relations]
            owners += [(d.key, d.name) for d in rt.documents] + [(p.key, p.name) for p in rt.panels]
            for k, owner in owners:
                if k is None:
                    continue
                if k in RESERVED_KEYS:
                    raise SpecError(f"{rt.qname}: {owner!r} uses reserved key {k!r}")
                if k in keys:
                    raise SpecError(f"{rt.qname}: key {k!r} used by both {keys[k]!r} and {owner!r}")
                keys[k] = owner


def _query(svc: str, d: dict, where: str, *, items_required: bool = False) -> Query:
    describe = None
    if (dd := d.get("describe")) is not None:
        dw = f"{where}:describe"
        batch = dd.get("batch", 100)
        if not isinstance(batch, int) or batch < 1:
            raise SpecError(f"{dw}: batch must be a positive integer")
        describe = Describe(_query(svc, dd, dw, items_required=True), _req(dd, "ids", dw), batch)
    max_items = d.get("max_items")
    if max_items is not None and (not isinstance(max_items, int) or max_items < 1):
        raise SpecError(f"{where}: max_items must be a positive integer")
    return Query(
        d.get("service", svc),
        _req(d, "op", where),
        d.get("params", {}),
        _req(d, "items", where) if items_required else d.get("items"),
        tuple(d.get("empty_on", ())),
        describe,
        max_items,
    )


def _req(d: dict, key: str, where: str) -> Any:
    if not isinstance(d, dict) or key not in d:
        raise SpecError(f"{where}: missing {key!r}")
    return d[key]


def _key(k: Any) -> str | None:
    return None if k is None else str(k)
