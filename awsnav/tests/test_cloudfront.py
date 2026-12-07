"""CloudFront through the generic engine: distributions, origins, behaviors,
invalidations, functions and origin access controls against moto, and the
links to and from ACM, S3 and ELB. moto doesn't implement the policy types, so
those run against botocore's Stubber."""

import datetime as dt

import boto3
import pytest
from botocore.stub import Stubber

from awsnav.app import DocumentScreen, ListScreen, PanelScreen
from awsnav.engine import Engine, Target
from awsnav.invoker import Invoker

from test_app import crumbs, open_root, rows, run, select_row, settle


@pytest.fixture
def h(env):
    engine, ids = env

    class H:
        e = engine

        @staticmethod
        def get(qname):
            return engine.registry.get(qname)

        @staticmethod
        def items(qname, params=None):
            return engine.fetch(Target(H.get(qname), params or {}))

        @staticmethod
        def dist(dist_id):
            return next(d for d in H.items("cloudfront.Distribution") if d["Id"] == dist_id)

        @staticmethod
        def follow(qname, name, item, ctx=None):
            target = engine.follow(H.get(qname).relation(name), item, ctx)
            return target, engine.fetch(target)

        @staticmethod
        def labels(qname, name, item, ctx=None):
            target, items = H.follow(qname, name, item, ctx)
            return [target.rtype.item_label(i) for i in items]

        @staticmethod
        def doc(qname, item, name, ctx=None):
            rt = H.get(qname)
            return engine.document(rt, next(d for d in rt.documents if d.name == name), item, ctx)

    H.ids = ids
    return H


def test_roots(h):
    roots = dict(h.e.roots())
    assert [rt.title for rt in roots["CloudFront"]] == [
        "Distributions", "Functions", "Origin Access Controls",
        "Cache Policies", "Origin Request Policies", "Response Headers Policies"]


def test_distributions(h):
    rt = h.get("cloudfront.Distribution")
    rows = {rt.item_label(d): rt.row(d) for d in h.items("cloudfront.Distribution")}
    web = rows["www.example.com"]
    assert web[0] == h.ids["cf_web"] and web[1] == h.ids["cf_web_domain"] and web[4] == "yes"
    # no alias: labelled by its cloudfront.net domain
    archive = next(r for label, r in rows.items() if label.endswith(".cloudfront.net"))
    assert archive[0] == h.ids["cf_archive"] and archive[4] == "no"


def test_details_panel_and_tags(h):
    rt = h.get("cloudfront.Distribution")
    web = h.dist(h.ids["cf_web"])
    assert rt.enter == "Details"
    props = {v.label: v.value for v in h.e.panel(rt, rt.panels[0], web)}
    assert props["Certificate"] == h.ids["cert_imported"]
    assert props["Minimum TLS"] == "TLSv1.2_2021"
    assert props["Logging"] == "prod-logs-demo.s3.amazonaws.com/cloudfront/"
    assert props["Behaviors"] == "2" and props["Origins"] == "2"
    assert props["Geo Restriction"] == "none"
    archive = {v.label: v.value for v in h.e.panel(rt, rt.panels[0], h.dist(h.ids["cf_archive"]))}
    assert archive["Certificate"] == "CloudFront default" and archive["Logging"] == "off"
    assert h.e.tags(rt, web) == [("env", "prod"), ("team", "web")]
    assert '"CallerReference": "web"' in h.doc("cloudfront.Distribution", web, "Config").text


def test_origins(h):
    web = h.dist(h.ids["cf_web"])
    target, origins = h.follow("cloudfront.Distribution", "Origins", web)
    rt = target.rtype
    by_id = {o["Id"]: o for o in origins}
    assert {k: rt.row(o)[3] for k, o in by_id.items()} == {"app": "Custom", "assets": "S3"}

    ctx = target.params
    app, assets = by_id["app"], by_id["assets"]
    assert h.labels("cloudfront.Origin", "Load Balancer", app, ctx) == ["prod-web"]
    assert not rt.relation("Bucket").available(app, "app", ctx)
    assert h.labels("cloudfront.Origin", "Bucket", assets, ctx) == ["prod-assets-demo"]
    assert h.labels("cloudfront.Origin", "Origin Access Control", assets, ctx) == ["assets-oac"]
    assert not rt.relation("Origin Access Control").available(app, "app", ctx)
    assert h.labels("cloudfront.Origin", "Behaviors", assets, ctx) == ["/static/*"]
    assert h.labels("cloudfront.Origin", "Distribution", assets, ctx) == ["www.example.com"]


def test_behaviors(h):
    web = h.dist(h.ids["cf_web"])
    target, behaviors = h.follow("cloudfront.Distribution", "Behaviors", web)
    rt, ctx = target.rtype, target.params
    assert [rt.item_label(b) for b in behaviors] == ["/static/*", "Default (*)"]  # default last
    static, default = behaviors
    assert rt.row(default)[7] == "viewer-request"
    assert h.labels("cloudfront.CacheBehavior", "Functions", default, ctx) == ["index-rewrite"]
    assert not rt.relation("Functions").available(static, "/static/*", ctx)
    assert h.labels("cloudfront.CacheBehavior", "Origin", static, ctx) == ["assets"]
    assert not rt.relation("Origin Request Policy").available(static, "/static/*", ctx)


def test_invalidations(h):
    web = h.dist(h.ids["cf_web"])
    target, invalidations = h.follow("cloudfront.Distribution", "Invalidations", web)
    paths = sorted(h.doc("cloudfront.Invalidation", i, "Paths", target.params).text for i in invalidations)
    assert paths == ["/*", "/index.html\n/static/app.js"]
    assert h.labels("cloudfront.Invalidation", "Distribution", invalidations[0], target.params) == ["www.example.com"]


def test_function(h):
    rt = h.get("cloudfront.Function")
    (fn,) = h.items("cloudfront.Function")
    assert rt.item_label(fn) == "index-rewrite" and rt.enter == "Code"
    code = h.doc("cloudfront.Function", fn, "Code")
    assert code.filename == "index-rewrite.js" and "index.html" in code.text
    assert h.labels("cloudfront.Function", "Distributions", fn) == ["www.example.com"]


def test_origin_access_control(h):
    (oac,) = h.items("cloudfront.OriginAccessControl")
    assert oac["Id"] == h.ids["cf_oac"]
    assert h.labels("cloudfront.OriginAccessControl", "Distributions", oac) == ["www.example.com"]


def test_links_in_from_other_services(h):
    (cert,) = h.e.fetch(h.e.lookup(h.ids["cert_imported"]))
    assert h.labels("acm.CertificateDetail", "Distributions", cert) == ["www.example.com"]

    buckets = {b["Name"]: b for b in h.items("s3.Bucket")}
    assert h.labels("s3.Bucket", "Distributions", buckets["prod-assets-demo"]) == ["www.example.com"]
    # a website-endpoint origin
    assert [d["Id"] for d in h.follow("s3.Bucket", "Distributions", buckets["eu-archive-demo"])[1]] == [h.ids["cf_archive"]]
    assert h.follow("s3.Bucket", "Distributions", buckets["prod-logs-demo"])[1] == []  # logging isn't an origin

    (lb,) = h.items("elbv2.LoadBalancer", {"LoadBalancerArns": [h.ids["lb"]]})
    assert h.labels("elbv2.LoadBalancer", "Distributions", lb) == ["www.example.com"]


def test_lookups(h):
    target = h.e.lookup(h.ids["cf_web_arn"])
    assert target.rtype.qname == "cloudfront.Distribution"
    assert [d["Id"] for d in h.e.fetch(target)] == [h.ids["cf_web"]]
    target = h.e.lookup(h.ids["cf_function"])
    assert target.rtype.qname == "cloudfront.Function"
    assert [f["Name"] for f in h.e.fetch(target)] == ["index-rewrite"]



def test_walk_distribution_by_keys(env):
    async def scenario(pilot, ids):
        app = pilot.app
        await open_root(pilot, "cloudfront.Distribution")
        select_row(app, 0, ids["cf_web"])
        await pilot.pause()
        await pilot.press("enter")  # `enter: Details`
        await settle(pilot, lambda: isinstance(app.screen, PanelScreen) and app.screen.values)
        assert app.screen.values["Certificate"] == ids["cert_imported"]

        await pilot.press("escape", "B")  # Behaviors
        await settle(pilot, lambda: crumbs(app).endswith("www.example.com › Behaviors") and rows(app) == 2)
        select_row(app, 0, "Default (*)")
        await pilot.pause()
        assert app.screen.check_action("relation", ("Origin Request Policy",)) is None  # none set
        await pilot.press("F")  # the viewer-request function
        await settle(pilot, lambda: crumbs(app).endswith("Functions") and rows(app) == 1)
        await pilot.press("enter")  # `enter: Code`
        await settle(pilot, lambda: isinstance(app.screen, DocumentScreen) and app.screen.text)
        assert "index.html" in app.screen.text

        for _ in range(3):
            await pilot.press("escape")
        await settle(pilot, lambda: isinstance(app.screen, ListScreen) and crumbs(app).endswith("Distributions"))
        await pilot.press("C")  # its ACM certificate
        await settle(pilot, lambda: crumbs(app).endswith("Certificate") and rows(app) == 1)
        await pilot.press("D")  # and back to the distributions using it
        await settle(pilot, lambda: crumbs(app).endswith("Distributions") and rows(app) == 1)

    run(env, scenario)


# -- policies: moto doesn't implement them, so botocore's Stubber ------------

NOW = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
OPTIMIZED = "658327ea-f89d-4fab-a63d-7e88639e58f6"


@pytest.fixture
def stub(env):
    engine, _ = env
    invoker = Invoker(boto3.Session(region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x"))
    stubber = Stubber(invoker.client("cloudfront"))
    with stubber:
        yield Engine(engine.registry, invoker), stubber
    stubber.assert_no_pending_responses()


def _behavior(cache_policy, **extra):
    return {"TargetOriginId": "o", "ViewerProtocolPolicy": "allow-all", "CachePolicyId": cache_policy, **extra}


def _summary(dist_id, default, behaviors=()):
    return {
        "Id": dist_id, "ARN": f"arn:aws:cloudfront::123456789012:distribution/{dist_id}", "Status": "Deployed",
        "LastModifiedTime": NOW, "DomainName": f"{dist_id.lower()}.cloudfront.net", "Aliases": {"Quantity": 0},
        "Origins": {"Quantity": 1, "Items": [{"Id": "o", "DomainName": "example.com"}]},
        "DefaultCacheBehavior": default,
        "CacheBehaviors": {"Quantity": len(behaviors), "Items": [dict(b, PathPattern=f"/p{i}/*") for i, b in enumerate(behaviors)]},
        "CustomErrorResponses": {"Quantity": 0}, "Comment": "", "PriceClass": "PriceClass_All", "Enabled": True,
        "ViewerCertificate": {}, "Restrictions": {"GeoRestriction": {"RestrictionType": "none", "Quantity": 0}},
        "WebACLId": "", "HttpVersion": "http2", "IsIPV6Enabled": True, "Staging": False,
    }


def test_cache_policies(h, stub):
    e, s = stub
    rt = h.get("cloudfront.CachePolicy")
    params = {"EnableAcceptEncodingGzip": True, "HeadersConfig": {"HeaderBehavior": "none"},
              "CookiesConfig": {"CookieBehavior": "none"}, "QueryStringsConfig": {"QueryStringBehavior": "all"}}
    s.add_response("list_cache_policies", {"CachePolicyList": {"MaxItems": 100, "Quantity": 1, "Items": [{
        "Type": "managed", "CachePolicy": {"Id": OPTIMIZED, "LastModifiedTime": NOW, "CachePolicyConfig": {
            "Name": "Managed-CachingOptimized", "MinTTL": 1, "DefaultTTL": 86400, "MaxTTL": 31536000,
            "ParametersInCacheKeyAndForwardedToOrigin": params}}}]}}, {})
    (policy,) = e.fetch(Target(rt))
    assert rt.item_label(policy) == "Managed-CachingOptimized"
    assert rt.row(policy)[1:5] == ["Managed", "1", "86400", "31536000"]
    assert rt.row(policy)[7] == "all"

    # used as the default behavior of one distribution and a path behavior of another
    s.add_response("list_distributions", {"DistributionList": {"Marker": "", "MaxItems": 100, "IsTruncated": False,
        "Quantity": 3, "Items": [_summary("EDEFAULT", _behavior(OPTIMIZED)),
                                 _summary("EPATH", _behavior("other"), [_behavior(OPTIMIZED)]),
                                 _summary("ENONE", _behavior("other"))]}}, {})
    target = e.follow(rt.relation("Distributions"), policy)
    assert [d["Id"] for d in e.fetch(target)] == ["EDEFAULT", "EPATH"]
    assert '"Name": "Managed-CachingOptimized"' in e.document(rt, rt.documents[0], policy).text


def test_empty_policy_list(h, stub):
    e, s = stub
    s.add_response("list_origin_request_policies", {"OriginRequestPolicyList": {"MaxItems": 100, "Quantity": 0}}, {})
    assert e.fetch(Target(h.get("cloudfront.OriginRequestPolicy"))) == []


def test_response_headers_policies(h, stub):
    e, s = stub
    rt = h.get("cloudfront.ResponseHeadersPolicy")
    s.add_response("list_response_headers_policies", {"ResponseHeadersPolicyList": {"MaxItems": 100, "Quantity": 1, "Items": [{
        "Type": "custom", "ResponseHeadersPolicy": {"Id": "rhp-1", "LastModifiedTime": NOW, "ResponseHeadersPolicyConfig": {
            "Name": "security", "SecurityHeadersConfig": {"FrameOptions": {"Override": True, "FrameOption": "DENY"}},
            "CustomHeadersConfig": {"Quantity": 1, "Items": [{"Header": "X-Env", "Value": "prod", "Override": True}]}}}}]}}, {})
    (policy,) = e.fetch(Target(rt))
    assert rt.row(policy)[:5] == ["security", "Custom", "no", "yes", "X-Env"]
