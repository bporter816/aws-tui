"""Offline spec checker: validates every spec against the botocore API models.

Checks that operations exist, parameter names exist (including nested
structures like EC2 `Filters`), required inputs are supplied, every JMESPath
expression only touches fields that exist in the response shapes, and that a
list-valued parameter isn't fed a scalar (or vice versa). `$ctx.X` references
are checked against the input shape of the listing the item came from.
No credentials needed.

JMESPath is evaluated abstractly over botocore shapes, extended with:
- Union: `[CommonPrefixes, Contents][]` yields CommonPrefix | Object; a field
  is valid if any member has it.
- Record: `{Id: Id, Target: TopicArn}` yields a synthetic structure.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

import botocore.session
from botocore.model import ListShape, MapShape, Shape, StructureShape

from . import expr
from .spec import Query, Registry, ResourceType


class CheckError(Exception):
    pass


class _Sentinel:
    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:
        return self.name


ANY = _Sentinel("ANY")  # unknown / not statically checkable
SCALAR = _Sentinel("scalar")  # a known non-list value of unknown shape
LIT = _Sentinel("literal")  # a JMESPath literal; dropped from unions (`x || \`[]\``)


@dataclass
class ListTy:
    elem: Any


@dataclass
class Union:
    options: list


@dataclass
class Record:
    name: str
    fields: dict


def union(types: list) -> Any:
    flat: list = []
    for t in types:
        for o in t.options if isinstance(t, Union) else [t]:
            if o is LIT or any(o is f for f in flat):
                continue
            if o is ANY:
                return ANY
            flat.append(o)
    if not flat:
        return ANY
    return flat[0] if len(flat) == 1 else Union(flat)


def _each(ty, fn: Callable[[Any], Any]) -> Any:
    """Apply fn to each union member; succeed if any member does."""
    if not isinstance(ty, Union):
        return fn(ty)
    results, first_err = [], None
    for o in ty.options:
        try:
            results.append(fn(o))
        except CheckError as e:
            first_err = first_err or e
    if not results:
        raise first_err
    return union(results)


def _is_list(ty) -> bool:
    if isinstance(ty, Union):
        return all(_is_list(o) for o in ty.options)
    return isinstance(ty, (ListShape, ListTy))


def _elem(ty, what: str):
    def one(t):
        if t is ANY:
            return ANY
        if isinstance(t, ListShape):
            return t.member
        if isinstance(t, ListTy):
            return t.elem
        raise CheckError(f"{what}: expected a list, got {_name(t)}")

    return _each(ty, one)


def _name(ty) -> str:
    if isinstance(ty, Shape):
        return f"{ty.type_name} {ty.name}"
    if isinstance(ty, ListTy):
        return f"list of {_name(ty.elem)}"
    if isinstance(ty, Union):
        return " | ".join(_name(o) for o in ty.options)
    if isinstance(ty, Record):
        return f"record {{{', '.join(ty.fields)}}}"
    return repr(ty)


_FUNCTIONS = set(expr._Functions().FUNCTION_TABLE)


def _field(name: str):
    def one(ty):
        if ty is ANY or ty is LIT:
            return ANY
        if isinstance(ty, StructureShape):
            if name not in ty.members:
                raise CheckError(f"no field {name!r} on {ty.name} (has: {', '.join(sorted(ty.members))})")
            return ty.members[name]
        if isinstance(ty, Record):
            if name not in ty.fields:
                raise CheckError(f"no field {name!r} on {_name(ty)}")
            return ty.fields[name]
        if isinstance(ty, MapShape):
            return ty.value
        if _is_list(ty):
            raise CheckError(f"field {name!r} applied to {_name(ty)}; use [].{name}")
        raise CheckError(f"field {name!r} applied to {_name(ty)}")

    return one


def eval_type(node: dict, ty) -> Any:
    """Abstractly evaluate a JMESPath AST node over a botocore shape."""
    t = node["type"]
    kids = node.get("children", [])
    if t == "field":
        return _each(ty, _field(node["value"]))
    if t in ("subexpression", "pipe"):
        # `a.b.c` parses as one subexpression with three children
        for k in kids:
            ty = eval_type(k, ty)
        return ty
    if t == "index_expression":
        left = eval_type(kids[0], ty)
        return _elem(left, "index") if kids[1]["type"] == "index" else left
    if t == "projection":
        elem = _elem(eval_type(kids[0], ty), "projection")
        return ListTy(_each(elem, lambda e: eval_type(kids[1], e)))
    if t == "flatten":
        inner = _elem(eval_type(kids[0], ty), "flatten")
        return ListTy(_each(inner, lambda i: _elem(i, "flatten") if _is_list(i) else i))
    if t == "filter_projection":
        elem = _elem(eval_type(kids[0], ty), "filter")
        _each(elem, lambda e: eval_type(kids[2], e))
        return ListTy(_each(elem, lambda e: eval_type(kids[1], e)))
    if t in ("identity", "current"):
        return ty
    if t == "literal":
        return LIT
    if t == "comparator":
        for k in kids:
            eval_type(k, ty)
        return SCALAR
    if t == "or_expression":
        return union([eval_type(kids[0], ty), eval_type(kids[1], ty)])
    if t == "and_expression":
        eval_type(kids[0], ty)
        return eval_type(kids[1], ty)
    if t == "not_expression":
        eval_type(kids[0], ty)
        return SCALAR
    if t == "multi_select_list":
        return ListTy(union([eval_type(k, ty) for k in kids]))
    if t == "multi_select_dict":
        return Record("record", {k["value"]: union([eval_type(k["children"][0], ty)]) for k in kids})
    if t == "function_expression":
        if node["value"] not in _FUNCTIONS:
            raise CheckError(f"unknown function {node['value']!r}")
        args = [eval_type(k, ty) for k in kids]
        if node["value"] == "merge":
            return _merge(args)
        return ANY
    # expref, value_projection, slice...
    return ANY


def _merge(args: list) -> Any:
    """`merge(Shape, {Extra: ...})` is a record with the fields of all its
    arguments, later ones winning. Unknown if any argument isn't an object."""
    fields: dict = {}
    for a in args:
        if isinstance(a, StructureShape):
            fields.update(a.members)
        elif isinstance(a, Record):
            fields.update(a.fields)
        else:
            return ANY
    return Record("merged", fields)


def check_expr(source: str, ty) -> Any:
    try:
        ast = expr.compile_expr(source).parsed
    except Exception as e:  # noqa: BLE001 - jmespath raises several parse errors
        raise CheckError(f"bad expression {source!r}: {e}") from None
    try:
        return eval_type(ast, ty)
    except CheckError as e:
        raise CheckError(f"{source!r}: {e}") from None


@dataclass
class Env:
    """What `$.`, `$id` and `$ctx.` refer to while checking a template."""

    item: Any
    id: Any
    ctx: Any

    def ref(self, ref: str) -> Any:
        ns, path = expr.parse_ref(ref)
        if ns == "id":
            return self.id
        return check_expr(path, self.item if ns == "item" else self.ctx)


class Checker:
    def __init__(self, registry: Registry) -> None:
        self.registry = registry
        self.session = botocore.session.get_session()
        self.errors: list[str] = []

    def run(self) -> list[str]:
        for rt in self.registry.types.values():
            self._check_type(rt)
        return self.errors

    # -- helpers -----------------------------------------------------------

    def _op(self, service: str, op: str):
        model = self.session.get_service_model(service)
        if op not in model.operation_names:
            raise CheckError(f"{service} has no operation {op!r}")
        return model.operation_model(op)

    def _items_shape(self, q: Query):
        op = self._op(q.service, q.op)
        return op, check_expr(q.items, op.output_shape) if q.items else op.output_shape

    def _item_shape(self, rt: ResourceType):
        q = rt.list.describe.query if rt.list.describe else rt.list
        _, items = self._items_shape(q)
        if not _is_list(items) and items is not ANY:
            raise CheckError(f"{q.op} items {q.items!r} must yield a list, got {_name(items)}")
        return _elem(items, rt.qname)

    def _describe(self, rt: ResourceType, where: str) -> None:
        """The describe step: listed IDs must be a list, `ids` a list parameter,
        and the other parameters complete given `$ctx` (the list call's input)."""
        d = rt.list.describe
        _, listed = self._items_shape(rt.list)
        if not _is_list(listed) and listed is not ANY:
            raise CheckError(f"{where}: list.items {rt.list.items!r} must yield a list of IDs, got {_name(listed)}")
        op = self._op(d.query.service, d.query.op)
        ids = (op.input_shape.members if op.input_shape else {}).get(d.ids)
        if ids is None:
            raise CheckError(f"{where}: {d.query.op} has no {d.ids!r} parameter")
        if not isinstance(ids, ListShape):
            raise CheckError(f"{where}: {d.query.op}.{d.ids} isn't a list")
        env = Env(Record("describe", {}), ANY, self._ctx_shape(rt))
        self._params(d.query, {}, env, where, complete=True, extra=(d.ids,))

    def _template(self, tmpl, shape, env: Env, where: str) -> None:
        """Check a parameter template against an input shape."""
        if expr.is_ref(tmpl):
            ty = env.ref(tmpl)
            if ty is ANY or shape is None:
                return
            if isinstance(shape, ListShape) and not _is_list(ty):
                raise CheckError(f"{where}: {tmpl!r} is {_name(ty)} but {shape.name} wants a list; wrap it in [ ]")
            if not isinstance(shape, ListShape) and _is_list(ty):
                raise CheckError(f"{where}: {tmpl!r} is {_name(ty)} but {shape.name} wants a single value")
            return
        if isinstance(tmpl, list):
            if not isinstance(shape, ListShape):
                raise CheckError(f"{where}: got a list but {_name(shape)} isn't one")
            for el in tmpl:
                if expr.is_ref(el):
                    # a ref inside a list may yield a scalar or a list (flattened)
                    ty = env.ref(el)
                    if _is_list(ty):
                        ty = _elem(ty, where)
                    if _is_list(ty) and not isinstance(shape.member, ListShape):
                        raise CheckError(f"{where}: {el!r} yields nested lists")
                else:
                    self._template(el, shape.member, env, where)
            return
        if isinstance(tmpl, dict):
            if not isinstance(shape, StructureShape):
                raise CheckError(f"{where}: got a mapping but {_name(shape)} isn't a structure")
            for k, v in tmpl.items():
                name = k.rstrip("?")
                if name not in shape.members:
                    raise CheckError(f"{where}: {shape.name} has no member {name!r} (has: {', '.join(sorted(shape.members))})")
                self._template(v, shape.members[name], env, f"{where}.{name}")

    def _params(self, q: Query, params: dict, env: Env, where: str, *, complete: bool, extra: tuple = ()) -> None:
        op = self._op(q.service, q.op)
        input_shape = op.input_shape
        merged = {**q.params, **params}
        if input_shape is None:
            if merged:
                raise CheckError(f"{where}: {q.op} takes no parameters")
            return
        self._template(merged, input_shape, env, f"{where} -> {q.op}")
        for name in extra:
            if name not in input_shape.members:
                raise CheckError(f"{where}: {q.op} has no {name!r} parameter")
        if complete:
            # optional keys ("Prefix?") don't count towards required inputs
            given = {k for k in merged if not k.endswith("?")} | set(extra)
            missing = set(input_shape.required_members) - given
            if missing:
                raise CheckError(f"{where}: {q.op} requires {sorted(missing)}")

    def _ctx_shape(self, rt: ResourceType):
        """`$ctx` for items of `rt` is the input of the call that listed them."""
        try:
            return self._op(rt.list.service, rt.list.op).input_shape or Record(rt.list.op, {})
        except CheckError:
            return ANY

    def _guard(self, where: str, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except CheckError as e:
            msg = str(e)
            self.errors.append(msg if msg.startswith(where) else f"{where}: {msg}")
            return None

    # -- per type ----------------------------------------------------------

    def _check_type(self, rt: ResourceType) -> None:
        w = rt.qname
        item = self._guard(w, self._item_shape, rt)
        if item is None:
            return
        id_ty = self._guard(f"{w}.id", check_expr, rt.id, item) or ANY
        env = Env(item, id_ty, self._ctx_shape(rt))
        self._guard(f"{w}.label", check_expr, rt.label, item)
        for col, e in rt.columns.items():
            self._guard(f"{w}.columns[{col}]", check_expr, e, item)
        root_env = Env(item, id_ty, Record("root", {}))
        self._guard(f"{w}.list", self._params, rt.list, {}, root_env, f"{w}.list", complete=rt.root)
        if rt.list.describe:
            self._guard(f"{w}.list.describe", self._describe, rt, f"{w}.list.describe")

        for rel in rt.relations:
            rw = f"{w}.relations[{rel.name}]"
            target = self.registry.get(rel.target)
            if rel.when:
                self._guard(rw, check_expr, rel.when, item)
            if rel.params:
                self._guard(rw, self._params, target.list, rel.params, env, rw, complete=True)
            if rel.match:
                t_item = self._guard(rw, self._item_shape, target)
                if t_item is not None:
                    for path, tmpl in rel.match.items():
                        self._guard(rw, check_expr, path, t_item)
                        if expr.is_ref(tmpl):
                            self._guard(rw, env.ref, tmpl)

        for doc in rt.documents:
            dw = f"{w}.documents[{doc.name}]"
            for e in (doc.when, doc.filename):
                if e:
                    self._guard(dw, check_expr, e, item)
            if doc.query is None:
                self._guard(dw, check_expr, doc.path, item)
                continue
            op = self._guard(dw, self._op, doc.query.service, doc.query.op)
            if op:
                extra = ("Range",) if doc.range else ()
                self._guard(dw, self._params, doc.query, {}, env, dw, complete=True, extra=extra)
                self._guard(dw, check_expr, doc.path, op.output_shape)

        for panel in rt.panels:
            if panel.when:
                self._guard(f"{w}.panels[{panel.name}]", check_expr, panel.when, item)
            for row in panel.rows:
                pw = f"{w}.panels[{panel.name}][{row.label}]"
                op = self._guard(pw, self._op, row.query.service, row.query.op)
                if op:
                    self._guard(pw, self._params, row.query, {}, env, pw, complete=True)
                    self._guard(pw, check_expr, row.path, op.output_shape)

        if rt.tags:
            tw = f"{w}.tags"
            if rt.tags.inline:
                self._guard(tw, check_expr, rt.tags.inline, item)
            else:
                q = rt.tags.query
                self._guard(tw, self._params, q, {}, env, tw, complete=True)
                self._guard(tw, self._items_shape, q)

        if rt.lookup is not None:
            lw = f"{w}.lookup"
            groups = Record("pattern groups", {g: SCALAR for g in rt.lookup.pattern.groupindex})
            lenv = Env(Record("lookup", {}), SCALAR, groups)
            self._guard(lw, self._params, rt.list, rt.lookup.params, lenv, lw, complete=True)
            for path, tmpl in rt.lookup.match.items():
                self._guard(lw, check_expr, path, item)
                if expr.is_ref(tmpl):
                    self._guard(lw, lenv.ref, tmpl)


def check(registry: Registry | None = None) -> list[str]:
    return Checker(registry or Registry.load()).run()
