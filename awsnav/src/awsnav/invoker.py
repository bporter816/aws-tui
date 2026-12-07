"""Generic AWS caller: any operation by name, paginated, cached.

This is the only module that talks to boto3. Every resource type, relation,
tag lookup and document goes through `Invoker.run`.
"""

from __future__ import annotations

import json
import threading
from typing import Any

import boto3
from botocore import xform_name
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.response import StreamingBody

from . import expr
from .spec import Query

# (input token, output token) pairs for operations boto3 has no paginator for.
_MANUAL_TOKENS = [("NextToken", "NextToken"), ("Marker", "NextMarker")]


class Invoker:
    def __init__(self, session: boto3.Session | None = None) -> None:
        self.session = session or boto3.Session()
        self._clients: dict[str, Any] = {}
        self._cache: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._config = Config(retries={"mode": "adaptive", "max_attempts": 8})

    @property
    def region(self) -> str | None:
        return self.session.region_name

    @property
    def profile(self) -> str:
        return self.session.profile_name

    def client(self, service: str):
        with self._lock:  # Session isn't thread-safe; clients are.
            if service not in self._clients:
                self._clients[service] = self.session.client(service, config=self._config)
            return self._clients[service]

    def run(self, query: Query, params: dict | None = None, *, refresh: bool = False) -> Any:
        """Call `query.op` with `params` (already resolved), follow pagination,
        and apply `query.items`. Returns a list when `items` projects a list,
        otherwise whatever the expression yields (or the whole response).
        Error codes in `query.empty_on` yield [] (with `items`) or None."""
        params = {**query.params, **(params or {})}
        key = json.dumps([query.service, query.op, params, query.items, query.max_items], sort_keys=True, default=str)
        if not refresh and key in self._cache:
            return self._cache[key]
        try:
            result = self._call(query, params)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") not in query.empty_on:
                raise
            result = [] if query.items else None
        if query.describe is not None:
            result = self._describe(query.describe, result or [], params)
        self._cache[key] = result
        return result

    def _describe(self, describe, ids: list, list_params: dict) -> list:
        """Expand listed IDs into full records, `describe.batch` IDs per call."""
        q = describe.query
        params = expr.resolve(q.params, None, None, list_params)
        if params is expr.UNRESOLVED:
            raise ValueError(f"{q.op}: parameters don't resolve from {list_params}")
        bare = Query(q.service, q.op, {}, q.items, q.empty_on, max_items=q.max_items)
        out: list = []
        for i in range(0, len(ids), describe.batch):
            out.extend(self.run(bare, {**params, describe.ids: ids[i:i + describe.batch]}) or [])
        return out

    def invalidate(self) -> None:
        self._cache.clear()

    def _call(self, query: Query, params: dict) -> Any:
        client = self.client(query.service)
        method = xform_name(query.op)
        pages = self._pages(client, query.op, method, params)
        if query.items is None:
            return next(iter(pages))
        out: list = []
        for page in pages:
            value = expr.search(query.items, page)
            if not isinstance(value, list):
                return value  # scalar/object result: single-page semantics
            out.extend(value)
            if query.max_items and len(out) >= query.max_items:
                return out[: query.max_items]  # the paginator is lazy: no more calls
        return out

    def _pages(self, client, op: str, method: str, params: dict):
        if client.can_paginate(method):
            yield from client.get_paginator(method).paginate(**params)
            return
        model = client.meta.service_model.operation_model(op)
        in_members = model.input_shape.members if model.input_shape else {}
        out_members = model.output_shape.members if model.output_shape else {}
        tokens = next(((i, o) for i, o in _MANUAL_TOKENS if i in in_members and o in out_members), None)
        call = getattr(client, method)
        page = _read_bodies(call(**params))
        yield page
        while tokens and page.get(tokens[1]):
            page = _read_bodies(call(**{**params, tokens[0]: page[tokens[1]]}))
            yield page


def _read_bodies(page: dict) -> dict:
    """Read streaming payloads (S3 GetObject) eagerly so results are cacheable.
    Callers bound the size with a Range parameter."""
    for k, v in page.items():
        if isinstance(v, StreamingBody):
            with v:
                page[k] = v.read()
    return page
