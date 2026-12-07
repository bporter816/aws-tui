"""S3 through the generic engine: folder navigation via $ctx, pagination,
empty_on, panels, documents (ranged, binary, empty), versions, lookups."""

import json

import pytest

from awsnav.engine import Target


@pytest.fixture
def s3(env):
    engine, ids = env
    reg = engine.registry

    class H:
        e = engine
        bucket_t = reg.get("s3.Bucket")
        object_t = reg.get("s3.Object")
        version_t = reg.get("s3.ObjectVersion")

        @staticmethod
        def bucket(name):
            return next(b for b in engine.fetch(Target(H.bucket_t)) if b["Name"] == name)

        @staticmethod
        def follow(rtype, name, item, ctx=None):
            target = engine.follow(rtype.relation(name), item, ctx)
            return target, engine.fetch(target)

        @staticmethod
        def ls(path):
            """List s3://bucket/prefix/ by walking relations from the bucket, like the UI does."""
            bucket, _, prefix = path.removeprefix("s3://").partition("/")
            target, items = H.follow(H.bucket_t, "Objects", H.bucket(bucket))
            for part in [p for p in prefix.split("/") if p]:
                folder = next(i for i in items if H.object_t.item_label(i) == part + "/")
                target, items = H.follow(H.object_t, "Open", folder, target.params)
            return target, items

        @staticmethod
        def obj(path):
            folder, _, name = path.rpartition("/")
            target, items = H.ls(folder + "/")
            return target.params, next(i for i in items if H.object_t.item_label(i) == name)

    return H, ids


def labels(rtype, items):
    return [rtype.item_label(i) for i in items]


def test_buckets(s3):
    h, ids = s3
    assert sorted(labels(h.bucket_t, h.e.fetch(Target(h.bucket_t)))) == sorted(ids["buckets"])


def test_folder_navigation_carries_bucket_in_ctx(s3):
    h, ids = s3
    target, items = h.ls(f"s3://{ids['assets']}")
    assert target.params == {"Bucket": ids["assets"], "Delimiter": "/"}
    # folders first (CommonPrefixes), then objects. (moto still lists "old/", whose only
    # key is behind a delete marker; real S3 doesn't, so ignore it.)
    names = [n for n in labels(h.object_t, items) if n != "old/"]
    assert names == ["config/", "css/", "images/", "js/", "logs/", "README.md", "empty.txt", "index.html"]

    target, items = h.ls(f"s3://{ids['assets']}/config/")
    assert target.params == {"Bucket": ids["assets"], "Delimiter": "/", "Prefix": "config/"}
    assert labels(h.object_t, items) == ["app.json"]

    # objects can't be "opened" as folders; the UI falls back to detail
    assert not h.object_t.relation("Open").available(items[0], items[0]["Key"], target.params)


def test_listing_paginates_past_1000_keys(s3):
    h, ids = s3
    _, items = h.ls(f"s3://{ids['logs']}/app/2024/12/")
    assert len(items) == 1005


def test_documents_text_binary_empty_and_truncated(s3):
    h, ids = s3
    doc = h.object_t.documents[0]
    ctx, item = h.obj(f"s3://{ids['assets']}/config/app.json")
    out = h.e.document(h.object_t, doc, item, ctx)
    assert json.loads(out.text)["version"] == 2 and out.filename == "config/app.json" and not out.binary

    ctx, item = h.obj(f"s3://{ids['assets']}/images/logo.png")
    out = h.e.document(h.object_t, doc, item, ctx)
    assert out.binary and out.text.startswith("00000000  89 50 4e 47")

    ctx, item = h.obj(f"s3://{ids['assets']}/empty.txt")  # ranged GET of 0 bytes => InvalidRange => empty
    assert h.e.document(h.object_t, doc, item, ctx).text == ""

    ctx, item = h.obj(f"s3://{ids['assets']}/logs/huge.log")
    out = h.e.document(h.object_t, doc, item, ctx)
    assert len(out.text.encode()) == 1024 * 1024
    assert out.note.startswith("Showing the first 1.0 MiB of 1.")


def test_versions_and_delete_markers(s3):
    h, ids = s3
    ctx, item = h.obj(f"s3://{ids['assets']}/config/app.json")
    target, versions = h.follow(h.object_t, "Versions", item, ctx)
    assert len(versions) == 2
    old = next(v for v in versions if not v["IsLatest"])
    out = h.e.document(h.version_t, h.version_t.documents[0], old, target.params)
    assert json.loads(out.text) == {"feature_flags": {"beta": False}}

    target = Target(h.version_t, {"Bucket": ids["assets"], "Prefix": "old/"})
    rows = {h.version_t.row(v)[2]: v for v in h.e.fetch(target)}
    assert set(rows) == {"Version", "Delete marker"}
    doc = h.version_t.documents[0]
    marker = rows["Delete marker"]
    assert not doc.available(marker, marker["VersionId"], target.params)


def test_tags_bucket_object_and_none(s3):
    h, ids = s3
    assert ("team", "web") in h.e.tags(h.bucket_t, h.bucket(ids["assets"]))
    assert h.e.tags(h.bucket_t, h.bucket(ids["logs"])) == []  # NoSuchTagSet => empty, not an error

    ctx, item = h.obj(f"s3://{ids['assets']}/config/app.json")
    assert h.e.tags(h.object_t, item, ctx) == [("owner", "web"), ("stage", "live")]

    _, items = h.ls(f"s3://{ids['assets']}")
    folder = items[0]
    assert not h.object_t.tags.available(folder, folder["Prefix"], {"Bucket": ids["assets"]})


def test_properties_panel(s3):
    h, ids = s3
    panel = h.bucket_t.panels[0]
    props = {v.label: v.value for v in h.e.panel(h.bucket_t, panel, h.bucket(ids["assets"]))}
    assert props["Region"] == "us-east-1"
    assert props["Versioning"] == "Enabled"
    assert props["Default Encryption"] == "AES256" and props["Bucket Key"] == "yes"
    assert props["Block Public ACLs"] == "yes" and props["Block Public Policy"] == "no"
    assert props["Static Website"] == "index: index.html"
    assert props["Access Logging"] == f"s3://{ids['logs']}/access/"
    assert props["Object Lock"] == "Disabled"  # ObjectLockConfigurationNotFoundError => default

    props = {v.label: v.value for v in h.e.panel(h.bucket_t, panel, h.bucket(ids["archive"]))}
    assert props["Region"] == "eu-west-1"
    assert props["Static Website"] == "Disabled" and props["Block Public ACLs"] == "not configured"


def test_metadata_panel(s3):
    h, ids = s3
    ctx, item = h.obj(f"s3://{ids['assets']}/config/app.json")
    props = {v.label: v.value for v in h.e.panel(h.object_t, h.object_t.panels[0], item, ctx)}
    assert props["Content Type"] == "application/json"
    assert props["Metadata › commit"] == "4c1131c"
    assert props["Version"]  # versioned bucket


def test_bucket_sub_resources(s3):
    h, ids = s3
    assets = h.bucket(ids["assets"])
    rows = lambda name: [h.e.registry.get(t.rtype.qname).row(i) for t, items in [h.follow(h.bucket_t, name, assets)] for i in items]
    assert rows("Lifecycle Rules")[0][:2] == ["expire-old-versions", "Enabled"]
    assert rows("CORS Rules")[0][1:3] == ["GET, HEAD", "https://example.com"]
    assert rows("Replication Rules")[0][4] == f"arn:aws:s3:::{ids['archive']}"
    assert rows("Notifications")[0][1] == "SQS"
    assert rows("Multipart Uploads")[0][:2] == ["videos/intro.mp4", ids["upload"]]
    # Not configured => empty table, not an error
    _, cors = h.follow(h.bucket_t, "CORS Rules", h.bucket(ids["logs"]))
    assert cors == []


def test_lookups(s3):
    h, ids = s3
    cases = [
        (f"s3://{ids['assets']}", "s3.Bucket", [ids["assets"]]),
        (f"arn:aws:s3:::{ids['logs']}", "s3.Bucket", [ids["logs"]]),  # Prefix + exact match
        (f"s3://{ids['assets']}/config/", "s3.Object", ["app.json"]),
        (f"s3://{ids['assets']}/config/app.json", "s3.Object", ["app.json"]),
    ]
    for value, qname, expected in cases:
        target = h.e.lookup(value)
        assert target.rtype.qname == qname, value
        assert labels(target.rtype, h.e.fetch(target)) == expected, value


def test_object_back_to_bucket(s3):
    h, ids = s3
    ctx, item = h.obj(f"s3://{ids['assets']}/index.html")
    _, buckets = h.follow(h.object_t, "Bucket", item, ctx)
    assert labels(h.bucket_t, buckets) == [ids["assets"]]
