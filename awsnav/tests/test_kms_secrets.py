"""KMS and Secrets Manager through the generic engine: keys reached every way
(home list, alias, grant, secret, function, ARN jump), secret values and
versions, and the links between the two services and Lambda."""

import asyncio
import json

import pytest

from awsnav.app import AwsNav, DocumentScreen, ListScreen
from awsnav.engine import Target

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
        def items(qname):
            return engine.fetch(Target(H.get(qname)))

        @staticmethod
        def item(qname, label):
            rt = H.get(qname)
            return next(i for i in H.items(qname) if rt.item_label(i) == label)

        @staticmethod
        def follow(qname, name, item, ctx=None):
            target = engine.follow(H.get(qname).relation(name), item, ctx)
            return target, engine.fetch(target)

        @staticmethod
        def labels(target_items):
            target, items = target_items
            return sorted(target.rtype.item_label(i) for i in items)

        @staticmethod
        def doc(qname, item, name, ctx=None):
            rt = H.get(qname)
            return engine.document(rt, next(d for d in rt.documents if d.name == name), item, ctx)

        @staticmethod
        def panel(qname, item, name="Details"):
            rt = H.get(qname)
            return {v.label: v.value for v in engine.panel(rt, next(p for p in rt.panels if p.name == name), item)}

    H.ids = ids
    return H


def test_roots(h):
    roots = dict(h.e.roots())
    assert [rt.title for rt in roots["KMS"]] == ["Keys", "Aliases"]
    assert [rt.title for rt in roots["Secrets Manager"]] == ["Secrets"]


def test_key_from_home_list(h):
    key_t = h.get("kms.Key")
    assert key_t.enter == "Details"
    key = next(k for k in h.items("kms.Key") if k["KeyArn"] == h.ids["data_key"])

    props = h.panel("kms.Key", key)
    assert props["Description"] == "Orders data at rest"
    assert props["Manager"] == "CUSTOMER" and props["State"] == "Enabled"
    assert props["Rotation"] == "yes"
    assert props["Deletion Date"] == "none"

    assert json.loads(h.doc("kms.Key", key, "Key Policy").text)["Statement"]
    assert ("team", "orders") in h.e.tags(key_t, key)  # TagKey/TagValue reshaped

    assert h.labels(h.follow("kms.Key", "Aliases", key)) == ["alias/orders-data"]
    assert h.labels(h.follow("kms.Key", "Grants", key)) == ["orders-api-decrypt"]
    assert h.labels(h.follow("kms.Key", "Secrets", key)) == ["prod/orders/db"]
    assert h.labels(h.follow("kms.Key", "Lambda Functions", key)) == ["orders-api"]


def test_alias_and_grant_open_full_key(h):
    alias_t = h.get("kms.Alias")
    assert alias_t.enter == "Key"
    alias = h.item("kms.Alias", "alias/release-signing")
    _, (key,) = h.follow("kms.Alias", "Key", alias)
    detail = h.get("kms.KeyDetail")
    assert detail.item_label(key) == "Release artifact signing"
    assert key["KeyArn"] == h.ids["signing_key"]  # DescribeKey's Arn, merged in as KeyArn
    # KeyDetail shares the Key relations, which read KeyArn.
    assert h.labels(h.follow("kms.KeyDetail", "Aliases", key)) == ["alias/release-signing"]

    data = next(k for k in h.items("kms.Key") if k["KeyArn"] == h.ids["data_key"])
    _, (grant,) = h.follow("kms.Key", "Grants", data)
    assert grant["Operations"] == ["Decrypt", "GenerateDataKey"]
    assert h.labels(h.follow("kms.Grant", "Key", grant)) == ["Orders data at rest"]


def test_secret_with_custom_key_and_rotation(h):
    secret_t = h.get("secretsmanager.Secret")
    db = h.item("secretsmanager.Secret", "prod/orders/db")
    assert secret_t.enter is None  # Enter shows metadata, never the value

    value = json.loads(h.doc("secretsmanager.Secret", db, "Value").text)
    assert value["username"] == "orders_app"
    assert ("team", "orders") in h.e.tags(secret_t, db)

    props = h.panel("secretsmanager.Secret", db)
    assert props["Rotation"] == "yes" and props["Rotate Every (days)"] == "30"
    assert props["KMS Key"] == h.ids["data_key"]

    assert h.labels(h.follow("secretsmanager.Secret", "KMS Key", db)) == ["Orders data at rest"]
    assert h.labels(h.follow("secretsmanager.Secret", "Rotation Function", db)) == ["secrets-rotator"]


def test_secret_with_default_key_versions_and_policy(h):
    secret_t = h.get("secretsmanager.Secret")
    api = h.item("secretsmanager.Secret", "prod/payments/api-key")
    assert secret_t.row(api)[2] == "no"  # rotation column, absent in the API
    assert not secret_t.relation("Rotation Function").available(api, api["ARN"])
    assert h.panel("secretsmanager.Secret", api)["KMS Key"] == "aws/secretsmanager"

    # No KmsKeyId: the link falls back to the service's default key alias.
    target, _ = h.follow("secretsmanager.Secret", "KMS Key", api)
    assert target.params == {"KeyId": "alias/aws/secretsmanager"}

    policy = json.loads(h.doc("secretsmanager.Secret", api, "Resource Policy").text)
    assert policy["Statement"][0]["Action"] == "secretsmanager:GetSecretValue"

    assert h.doc("secretsmanager.Secret", api, "Value").text == "pk_demo_new"
    target, versions = h.follow("secretsmanager.Secret", "Versions", api)
    by_label = {target.rtype.item_label(v): v for v in versions}
    assert set(by_label) == {"AWSCURRENT", "AWSPREVIOUS"}
    assert h.doc("secretsmanager.SecretVersion", by_label["AWSPREVIOUS"], "Value", target.params).text == "pk_demo_old"
    assert h.labels(h.follow("secretsmanager.SecretVersion", "Secret", by_label["AWSCURRENT"], target.params)) == [
        "prod/payments/api-key"]


def test_binary_secret_is_hexdump(h):
    cert = h.item("secretsmanager.Secret", "certs/client.p12")
    doc = h.doc("secretsmanager.Secret", cert, "Value")
    assert doc.binary and doc.text.startswith("00000000  00 01 02 03")


def test_lambda_kms_link(h):
    fn_t = h.get("lambda.Function")
    api = h.item("lambda.Function", "orders-api")
    assert h.labels(h.follow("lambda.Function", "KMS Key", api)) == ["Orders data at rest"]
    thumb = h.item("lambda.Function", "thumbnailer")
    assert not fn_t.relation("KMS Key").available(thumb, thumb["FunctionArn"])


def test_lookups(h):
    alias_arn = h.ids["data_key"].split(":key/")[0] + ":alias/orders-data"
    for value, qname, want in [
        (h.ids["data_key"], "kms.KeyDetail", ["Orders data at rest"]),
        (alias_arn, "kms.Alias", ["alias/orders-data"]),
        (h.ids["secrets"]["db"], "secretsmanager.Secret", ["prod/orders/db"]),
    ]:
        target = h.e.lookup(value)
        assert target.rtype.qname == qname, value
        assert [target.rtype.item_label(i) for i in h.e.fetch(target)] == want, value


def test_tui_secret_to_key_and_value(env):
    engine, _ = env

    async def main():
        app = AwsNav(engine, "demo")
        async with app.run_test(size=(180, 50)) as pilot:
            await open_root(pilot, "secretsmanager.Secret")
            assert rows(app) == 3
            # rows are in API order; the first is prod/orders/db
            await pilot.press("K")  # KMS Key
            await settle(pilot, lambda: crumbs(app).endswith("KMS Key") and rows(app) == 1)
            assert "prod/orders/db › KMS Key" in crumbs(app)
            await pilot.press("a")  # Aliases (shared Key relations)
            await settle(pilot, lambda: crumbs(app).endswith("Aliases") and rows(app) == 1)
            await pilot.press("escape", "escape")
            await settle(pilot, lambda: isinstance(app.screen, ListScreen) and crumbs(app).endswith("Secrets"))
            await pilot.press("v")  # Value
            await settle(pilot, lambda: isinstance(app.screen, DocumentScreen) and "orders_app" in (app.screen.text or ""))

    asyncio.run(main())
