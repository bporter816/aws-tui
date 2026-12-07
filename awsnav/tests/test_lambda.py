"""Lambda + CloudWatch Logs through the generic engine, including the links
to and from EC2, S3 and Logs."""

import json

import pytest

from awsnav.engine import Target


@pytest.fixture
def lam(env):
    engine, ids = env

    class H:
        e = engine
        fn_t = engine.registry.get("lambda.Function")

        @staticmethod
        def fn(name):
            return next(f for f in engine.fetch(Target(H.fn_t)) if f["FunctionName"] == name)

        @staticmethod
        def follow(rtype, name, item, ctx=None):
            target = engine.follow(rtype.relation(name), item, ctx)
            return target, engine.fetch(target)

        @staticmethod
        def get(qname):
            return engine.registry.get(qname)

        @staticmethod
        def facet(rtype, kind, name):
            return next(x for x in getattr(rtype, kind) if x.name == name)

    return H, ids


def test_functions_and_columns(lam):
    h, ids = lam
    fns = h.e.fetch(Target(h.fn_t))
    assert sorted(f["FunctionName"] for f in fns) == ids["functions"]
    row = dict(zip(h.fn_t.columns, h.fn_t.row(h.fn("orders-api"))))
    assert row["Runtime"] == "python3.12" and row["Memory (MB)"] == "512" and row["Layers"] == "1"


def test_versions_aliases_and_back(lam):
    h, _ = lam
    target, versions = h.follow(h.fn_t, "Versions", h.fn("orders-api"))
    assert [v["Version"] for v in versions] == ["$LATEST", "1", "2"]
    ver_t = h.get("lambda.Version")
    v2 = versions[2]
    _, aliases = h.follow(ver_t, "Aliases", v2, target.params)  # $ctx.FunctionName
    assert sorted(a["Name"] for a in aliases) == ["canary", "live"]

    alias_t = h.get("lambda.Alias")
    live = next(a for a in aliases if a["Name"] == "live")
    assert alias_t.row(live)[2] == '{"1":0.1}'  # weighted routing
    a_target, _ = h.follow(h.fn_t, "Aliases", h.fn("orders-api"))
    _, (ver,) = h.follow(alias_t, "Version", live, a_target.params)
    assert ver["Version"] == "2" and ver["Description"] == "quieter logging"
    env_doc = h.facet(ver_t, "documents", "Environment")
    assert json.loads(h.e.document(ver_t, env_doc, ver).text)["LOG_LEVEL"] == "warn"


def test_vpc_links_both_ways(lam):
    h, ids = lam
    api = h.fn("orders-api")
    _, sgs = h.follow(h.fn_t, "Security Groups", api)
    assert [g["GroupId"] for g in sgs] == [ids["app_sg"]]
    _, subnets = h.follow(h.fn_t, "Subnets", api)
    assert sorted(s["SubnetId"] for s in subnets) == sorted(ids["subnets"])

    # thumbnailer isn't in a VPC: the relations are unavailable, not "list every VPC"
    thumb = h.fn("thumbnailer")
    for name in ("VPC", "Subnets", "Security Groups"):
        assert not h.fn_t.relation(name).available(thumb, thumb["FunctionArn"])

    sg_t = h.get("ec2.SecurityGroup")
    sg = next(g for g in h.e.fetch(Target(sg_t)) if g["GroupId"] == ids["app_sg"])
    _, fns = h.follow(sg_t, "Lambda Functions", sg)
    assert [f["FunctionName"] for f in fns] == ["orders-api"]


def test_configuration_panel(lam):
    h, ids = lam
    panel = h.facet(h.fn_t, "panels", "Configuration")
    props = {v.label: v.value for v in h.e.panel(h.fn_t, panel, h.fn("orders-api"))}
    assert props["Handler"] == "app.handler"
    assert props["Tracing"] == "Active"
    assert props["Reserved Concurrency"] == "50"
    assert props["Function URL Auth"] == "AWS_IAM" and props["Function URL"].startswith("https://")
    assert props["Async Max Retries"] == "1" and props["Async On Failure"] == ids["dlq"]
    assert props["Log Group"] == "/aws/lambda/orders-api"

    # unconfigured features fall back to defaults instead of erroring
    props = {v.label: v.value for v in h.e.panel(h.fn_t, panel, h.fn("nightly-report"))}
    assert props["Reserved Concurrency"] == "unreserved"
    assert props["Function URL"] == "none"
    assert props["Async Max Retries"] == "2 (default)"


def test_policy_env_and_map_tags(lam):
    h, _ = lam
    api = h.fn("orders-api")
    policy = h.e.document(h.fn_t, h.facet(h.fn_t, "documents", "Resource Policy"), api)
    assert json.loads(policy.text)["Statement"][0]["Principal"]["Service"] == "apigateway.amazonaws.com"
    no_policy = h.e.document(h.fn_t, h.facet(h.fn_t, "documents", "Resource Policy"), h.fn("thumbnailer"))
    assert no_policy.text == ""  # ResourceNotFoundException => empty
    assert ("team", "orders") in h.e.tags(h.fn_t, api)  # ListTags returns a map


def test_triggers_and_s3_notification_link(lam):
    h, ids = lam
    _, (esm,) = h.follow(h.fn_t, "Triggers", h.fn("orders-api"))
    assert esm["UUID"] == ids["esm"] and esm["EventSourceArn"].endswith(":orders")
    esm_t = h.get("lambda.EventSourceMapping")
    _, (fn,) = h.follow(esm_t, "Function", esm)
    assert fn["FunctionName"] == "orders-api"

    # The S3 Notifications table reshapes Lambda targets; the ARN is a lookup link.
    notif_t = h.get("s3.Notification")
    rows = h.e.fetch(Target(notif_t, {"Bucket": ids["assets"]}))
    lambda_row = next(r for r in rows if r["Type"] == "Lambda")
    target = h.e.lookup(lambda_row["Target"])
    assert target.rtype.qname == "lambda.Function"
    assert [f["FunctionName"] for f in h.e.fetch(target)] == ["thumbnailer"]


def test_layers_and_reverse_link(lam):
    h, ids = lam
    layer_t, lv_t = h.get("lambda.Layer"), h.get("lambda.LayerVersion")
    (layer,) = h.e.fetch(Target(layer_t))
    assert layer_t.row(layer)[1] == "2"  # latest version
    _, versions = h.follow(layer_t, "Versions", layer)
    by_version = {v["Version"]: v for v in versions}
    assert set(by_version) == {1, 2}
    _, fns = h.follow(lv_t, "Functions", by_version[1])
    assert [f["FunctionName"] for f in fns] == ["thumbnailer"]

    # a layer version ARN in a function's detail view is a link
    target = h.e.lookup(ids["layers"][1])
    assert [v["Version"] for v in h.e.fetch(target)] == [2]


def test_lookups(lam):
    h, ids = lam
    base = ids["api"]
    for value, qname, want in [
        (base, "lambda.Function", ["orders-api"]),
        (base + ":1", "lambda.Version", ["1"]),
        (base + ":$LATEST", "lambda.Version", ["$LATEST"]),
        (base + ":live", "lambda.Alias", ["live"]),
        ("arn:aws:logs:us-east-1:123456789012:log-group:/aws/lambda/orders-api:*", "logs.LogGroup", ["/aws/lambda/orders-api"]),
    ]:
        target = h.e.lookup(value)
        assert target.rtype.qname == qname, value
        assert [target.rtype.item_label(i) for i in h.e.fetch(target)] == want, value


def test_logs_from_function(lam):
    h, _ = lam
    target, streams = h.follow(h.fn_t, "Log Streams", h.fn("orders-api"))
    assert target.params["logGroupName"] == "/aws/lambda/orders-api"
    assert [s["logStreamName"] for s in streams] == ["2026/12/05/[2]c9f0f895", "2026/12/04/[2]8f14e45f"]  # newest first

    stream_t = h.get("logs.LogStream")
    log = h.e.document(stream_t, stream_t.documents[0], streams[0], target.params)
    assert log.text.splitlines()[1].startswith("[ERROR] DynamoDB throttled")

    _, events = h.follow(stream_t, "Events", streams[1], target.params)
    assert len(events) == 30

    # thumbnailer logs lines without trailing newlines; lines() still gives one per line
    t_target, (t_stream,) = h.follow(h.fn_t, "Log Streams", h.fn("thumbnailer"))
    text = h.e.document(stream_t, stream_t.documents[0], t_stream, t_target.params).text
    assert len(text.splitlines()) == 5 and json.loads(text.splitlines()[0])["level"] == "INFO"

    # never-invoked function: no log group => empty, not an error
    _, none = h.follow(h.fn_t, "Log Streams", h.fn("nightly-report"))
    assert none == []


def test_log_group_back_to_function(lam):
    h, _ = lam
    group_t = h.get("logs.LogGroup")
    groups = {g["logGroupName"]: g for g in h.e.fetch(Target(group_t))}
    assert set(groups) == {"/aws/lambda/orders-api", "/aws/lambda/thumbnailer", "/ecs/web", "/elasticache/sessions/slow-log"}
    assert group_t.row(groups["/aws/lambda/orders-api"])[1] == "30"
    _, (fn,) = h.follow(group_t, "Function", groups["/aws/lambda/thumbnailer"])
    assert fn["FunctionName"] == "thumbnailer"
    _, none = h.follow(group_t, "Function", groups["/ecs/web"])
    assert none == []
    assert h.e.tags(group_t, groups["/aws/lambda/orders-api"]) == [("team", "orders")]
