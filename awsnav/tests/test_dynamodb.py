"""DynamoDB through the generic engine: tables reached every way (home list,
ARN or stream ARN jump, Lambda trigger), indexes, items as plain JSON,
backups, and the links to KMS and Lambda."""

import asyncio
import json
from dataclasses import replace

import pytest

from awsnav import expr
from awsnav.app import AwsNav, DocumentScreen, PanelScreen, ListScreen
from awsnav.engine import Engine, Target
from awsnav.invoker import Invoker

from test_app import crumbs, open_root, rows, settle


@pytest.fixture
def h(env):
    engine, ids = env

    class H:
        e = engine

        @staticmethod
        def get(qname):
            return engine.registry.get(qname)

        @staticmethod
        def follow(qname, name, item, ctx=None):
            target = engine.follow(H.get(qname).relation(name), item, ctx)
            return target, engine.fetch(target)

        @staticmethod
        def labels(target_items):
            target, items = target_items
            return sorted(target.rtype.item_label(i) for i in items)

        @staticmethod
        def panel(qname, item, name="Details"):
            rt = H.get(qname)
            return {v.label: v.value for v in engine.panel(rt, next(p for p in rt.panels if p.name == name), item)}

        @staticmethod
        def orders():
            _, (table,) = H.follow("dynamodb.Table", "Table", {"TableName": "orders"})
            return table

    H.ids = ids
    return H


def test_roots(h):
    roots = dict(h.e.roots())
    assert [rt.title for rt in roots["DynamoDB"]] == ["Tables", "Backups"]


def test_table_from_home_list(h):
    table_t = h.get("dynamodb.Table")
    assert table_t.enter == "Details"
    assert [i["TableName"] for i in h.e.fetch(Target(table_t))] == ["orders", "sessions"]

    props = h.panel("dynamodb.Table", {"TableName": "orders"})
    assert props["Partition Key"] == "pk" and props["Sort Key"] == "sk"
    assert props["Billing"] == "PAY_PER_REQUEST"
    assert props["Encryption"] == "KMS" and props["KMS Key"] == h.ids["data_key"]
    assert props["Stream"] == "NEW_AND_OLD_IMAGES"
    assert props["TTL Attribute"] == "expires_at" and props["Point-in-Time Recovery"] == "ENABLED"

    sessions = h.panel("dynamodb.Table", {"TableName": "sessions"})
    assert sessions["Sort Key"] == "none" and sessions["Billing"] == "PROVISIONED"
    assert sessions["Read Capacity"] == "5" and sessions["Stream"] == "disabled"
    assert sessions["Encryption"] == "AWS owned key"


def test_table_detail(h):
    detail_t = h.get("dynamodb.TableDetail")
    orders = h.orders()
    assert orders["TableArn"] == h.ids["orders_table"]
    assert ("team", "orders") in h.e.tags(detail_t, orders)
    assert h.labels(h.follow("dynamodb.TableDetail", "KMS Key", orders)) == ["Orders data at rest"]
    _, (esm,) = h.follow("dynamodb.TableDetail", "Triggers", orders)
    assert esm["UUID"] == h.ids["stream_esm"]

    _, (sessions,) = h.follow("dynamodb.Table", "Table", {"TableName": "sessions"})
    for name in ("KMS Key", "Triggers"):  # default encryption, no stream
        assert not detail_t.relation(name).available(sessions, sessions["TableArn"])


def test_indexes_and_their_items(h):
    target, indexes = h.follow("dynamodb.TableDetail", "Indexes", h.orders())
    by_name = {i["IndexName"]: i for i in indexes}
    index_t = h.get("dynamodb.Index")
    assert index_t.row(by_name["by-status"])[:5] == ["by-status", "Global", "status", "created", "INCLUDE"]
    assert index_t.row(by_name["by-total"])[:5] == ["by-total", "Local", "pk", "total", "KEYS_ONLY"]

    # The profile item has no `total`, so the local index is sparse.
    items_target, items = h.follow("dynamodb.Index", "Items", by_name["by-total"], target.params)
    assert items_target.params == {"TableName": "orders", "IndexName": "by-total"}
    assert len(items) == 12
    assert h.labels(h.follow("dynamodb.Index", "Table", by_name["by-total"], target.params)) == ["orders"]


def test_items_are_plain_json(h):
    item_t = h.get("dynamodb.Item")
    _, items = h.follow("dynamodb.Table", "Items", {"TableName": "orders"})
    assert len(items) == 13
    order = next(i for i in items if i["sk"] == {"S": "order#1000"})
    doc = json.loads(h.e.document(item_t, item_t.documents[0], order).text)
    assert doc == {"pk": "customer#100", "sk": "order#1000", "status": "PLACED", "created": "2026-12-01T10:00:00Z",
                   "total": 19.5, "gift": True, "lines": [{"sku": "SKU-0", "qty": 1}], "tags": ["priority", "web"],
                   "coupon": "WINTER10"}
    assert item_t.row(order)[0].startswith('{"pk":"customer#100","sk":"order#1000"')


def test_unmarshal_every_type():
    raw = {"s": {"S": "x"}, "n": {"N": "3"}, "f": {"N": "1.5"}, "b": {"B": b"\x00\x01"}, "t": {"BOOL": False},
           "z": {"NULL": True}, "ss": {"SS": ["b", "a"]}, "ns": {"NS": ["10", "2"]}, "bs": {"BS": [b"\x02"]},
           "l": {"L": [{"N": "1"}, {"S": "a"}]}, "m": {"M": {"k": {"L": []}}}}
    assert expr.search("unmarshal(@)", raw) == {
        "s": "x", "n": 3, "f": 1.5, "b": "AAE=", "t": False, "z": None, "ss": ["a", "b"], "ns": [2, 10],
        "bs": ["Ag=="], "l": [1, "a"], "m": {"k": []}}


def test_scan_stops_at_max_items(env, h, monkeypatch):
    """A 3-item cap with 2-item pages: two Scan calls, not seven."""
    engine, _ = env
    item_t = h.get("dynamodb.Item")
    monkeypatch.setattr(item_t, "list", replace(item_t.list, params={"Limit": 2}, max_items=3))
    invoker = Invoker(engine.invoker.session)
    calls = []
    real = invoker._pages
    monkeypatch.setattr(invoker, "_pages", lambda *a: (calls.append(1) or p for p in real(*a)))
    items = Engine(engine.registry, invoker).fetch(Target(item_t, {"TableName": "orders"}))
    assert len(items) == 3 and len(calls) == 2


def test_backups(h):
    backup_t = h.get("dynamodb.Backup")
    (backup,) = h.e.fetch(Target(backup_t))
    assert backup["BackupArn"] == h.ids["orders_backup"]
    assert h.labels(h.follow("dynamodb.Backup", "Table", backup)) == ["orders"]
    props = h.panel("dynamodb.Backup", backup)
    assert props["Table"] == "orders" and props["Status"] == "AVAILABLE"
    assert h.labels(h.follow("dynamodb.Table", "Backups", {"TableName": "orders"})) == ["orders-pre-migration"]


def test_lambda_trigger_links_to_table(h):
    esm_t = h.get("lambda.EventSourceMapping")
    esms = {e["UUID"]: e for e in h.e.fetch(Target(esm_t))}
    assert h.labels(h.follow("lambda.EventSourceMapping", "DynamoDB Table", esms[h.ids["stream_esm"]])) == ["orders"]
    sqs = esms[h.ids["esm"]]
    assert not esm_t.relation("DynamoDB Table").available(sqs, sqs["UUID"])


def test_lookups(h):
    for value, qname, want in [
        (h.ids["orders_table"], "dynamodb.TableDetail", ["orders"]),
        (h.ids["orders_stream"], "dynamodb.TableDetail", ["orders"]),
        (h.ids["orders_backup"], "dynamodb.Backup", ["orders-pre-migration"]),
    ]:
        target = h.e.lookup(value)
        assert target.rtype.qname == qname, value
        assert [target.rtype.item_label(i) for i in h.e.fetch(target)] == want, value


def test_tui_table_to_item(env):
    engine, _ = env

    async def main():
        app = AwsNav(engine, "demo")
        async with app.run_test(size=(180, 50)) as pilot:
            await open_root(pilot, "dynamodb.Table")
            assert rows(app) == 2
            await pilot.press("enter")  # Details (first row is orders)
            await settle(pilot, lambda: isinstance(app.screen, PanelScreen))
            await pilot.press("escape")
            await settle(pilot, lambda: isinstance(app.screen, ListScreen) and crumbs(app).endswith("Tables"))
            await pilot.press("i")  # Items
            await settle(pilot, lambda: crumbs(app).endswith("Items") and rows(app) == 13)
            await pilot.press("enter")  # Item document
            await settle(pilot, lambda: isinstance(app.screen, DocumentScreen) and '"pk": "customer#' in (app.screen.text or ""))

    asyncio.run(main())
