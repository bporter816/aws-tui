"""IAM through the generic engine: principals, their policies, the reverse
"attached to" view, and links to and from Lambda and EC2."""

import json

import pytest

from awsnav.engine import Target


@pytest.fixture
def iam(env):
    engine, ids = env

    class H:
        e = engine

        @staticmethod
        def get(qname):
            return engine.registry.get(qname)

        @staticmethod
        def item(qname, label):
            rt = H.get(qname)
            return next(i for i in engine.fetch(Target(rt)) if rt.item_label(i) == label)

        @staticmethod
        def follow(qname, name, item, ctx=None):
            target = engine.follow(H.get(qname).relation(name), item, ctx)
            return target, engine.fetch(target)

        @staticmethod
        def labels(target_items):
            target, items = target_items
            return sorted(target.rtype.item_label(i) for i in items)

        @staticmethod
        def doc(qname, item, ctx=None, name="Document"):
            rt = H.get(qname)
            d = next(d for d in rt.documents if d.name == name)
            return json.loads(engine.document(rt, d, item, ctx).text)

        @staticmethod
        def panel(qname, item, name="Details"):
            rt = H.get(qname)
            p = next(p for p in rt.panels if p.name == name)
            return {v.label: v.value for v in engine.panel(rt, p, item)}

    return H, ids


def test_roots(iam):
    h, _ = iam
    titles = dict(h.e.roots())["IAM"]
    assert [rt.title for rt in titles] == ["Roles", "Users", "Groups", "Managed Policies", "Instance Profiles"]
    # the home list shows only this account's policies, not the AWS-managed ones
    assert sorted(h.get("iam.Policy").item_label(p) for p in h.e.fetch(Target(h.get("iam.Policy")))) == [
        "dev-boundary", "orders-table-rw"]


def test_role_policies_and_trust(iam):
    h, ids = iam
    role = h.item("iam.Role", "lambda-exec")
    assert h.doc("iam.Role", role, name="Trust Policy")["Statement"][0]["Principal"]["Service"] == "lambda.amazonaws.com"

    attached = h.follow("iam.Role", "Attached Policies", role)
    assert h.labels(attached) == ["AWSLambdaBasicExecutionRole", "orders-table-rw"]

    # Enter on an attached policy opens the managed policy, AWS-managed included,
    # and its document is the *default* version.
    att_t = h.get("iam.RoleAttachedPolicy")
    assert att_t.enter == "Policy"
    by_name = {i["PolicyName"]: i for i in attached[1]}
    _, (aws_policy,) = h.follow("iam.RoleAttachedPolicy", "Policy", by_name["AWSLambdaBasicExecutionRole"])
    assert aws_policy["Arn"].startswith("arn:aws:iam::aws:policy/service-role/")
    _, (policy,) = h.follow("iam.RoleAttachedPolicy", "Policy", by_name["orders-table-rw"])
    assert policy["DefaultVersionId"] == "v2"
    assert "dynamodb:Query" in h.doc("iam.Policy", policy)["Statement"][0]["Action"]

    target, inline = h.follow("iam.Role", "Inline Policies", role)
    assert [i["PolicyName"] for i in inline] == ["send-to-dlq"]
    assert h.doc("iam.RolePolicy", inline[0], target.params)["Statement"][0]["Action"] == "sqs:SendMessage"

    props = h.panel("iam.Role", role)
    assert props["Permissions Boundary"] == ids["boundary"]
    assert ("team", "orders") in h.e.tags(h.get("iam.Role"), role)


def test_policy_versions_and_attachments(iam):
    h, ids = iam
    policy = h.item("iam.Policy", "orders-table-rw")
    target, versions = h.follow("iam.Policy", "Versions", policy)
    assert [(v["VersionId"], v["IsDefaultVersion"]) for v in versions] == [("v1", False), ("v2", True)]
    v1 = h.doc("iam.PolicyVersion", versions[0], target.params)  # $ctx.PolicyArn
    assert "dynamodb:Query" not in v1["Statement"][0]["Action"]

    _, entities = h.follow("iam.Policy", "Attached To", policy)
    rows = sorted((e["Type"], e["Name"]) for e in entities)
    assert rows == [("Group", "developers"), ("Role", "lambda-exec")]

    ent_t = h.get("iam.PolicyEntity")
    group_row = next(e for e in entities if e["Type"] == "Group")
    assert not ent_t.relation("Role").available(group_row, group_row["Id"])
    assert h.labels(h.follow("iam.PolicyEntity", "Group", group_row)) == ["developers"]
    assert ("team", "orders") in h.e.tags(h.get("iam.Policy"), policy)


def test_users_groups_both_ways(iam):
    h, _ = iam
    bob = h.item("iam.User", "bob")
    groups = h.follow("iam.User", "Groups", bob)
    assert h.labels(groups) == ["admins", "developers"]

    # A user's groups carry the full Group view: drill on into members.
    devs = next(g for g in groups[1] if g["GroupName"] == "developers")
    members = h.follow("iam.UserGroup", "Users", devs)
    assert h.labels(members) == ["alice", "bob"]
    alice = next(u for u in members[1] if u["UserName"] == "alice")
    assert ("team", "orders") in h.e.tags(h.get("iam.GroupUser"), alice)

    assert h.labels(h.follow("iam.Group", "Attached Policies", h.item("iam.Group", "admins"))) == ["AdministratorAccess"]
    target, inline = h.follow("iam.Group", "Inline Policies", devs)
    assert h.doc("iam.GroupPolicy", inline[0], target.params)["Statement"][0]["Action"] == "sts:AssumeRole"


def test_user_details_keys_and_mfa(iam):
    h, ids = iam
    alice = h.item("iam.User", "alice")
    props = h.panel("iam.User", alice)
    assert props["Permissions Boundary"] == "none"
    assert props["Password Reset Required"] in ("yes", "no") and props["Console Password"] != "none"
    assert props["Password Last Used"] == "never"

    _, (mfa,) = h.follow("iam.User", "MFA Devices", alice)
    assert mfa["SerialNumber"] == ids["mfa"]

    ci = h.item("iam.User", "ci-bot")
    ci_props = h.panel("iam.User", ci)
    assert ci_props["Console Password"] == "none"  # NoSuchEntity => default, not an error
    _, keys = h.follow("iam.User", "Access Keys", ci)
    assert {k["AccessKeyId"]: k["Status"] for k in keys} == {ids["ci_keys"][0]: "Inactive", ids["ci_keys"][1]: "Active"}
    key_t = h.get("iam.AccessKey")
    assert key_t.enter == "Last Used"
    assert "Service" in h.panel("iam.AccessKey", keys[0], "Last Used")

    target, (inline,) = h.follow("iam.User", "Inline Policies", ci)
    assert h.doc("iam.UserPolicy", inline, target.params)["Statement"][0]["Resource"].startswith("arn:aws:s3:::")


def test_links_with_lambda_and_ec2(iam):
    h, ids = iam
    role = h.item("iam.Role", "lambda-exec")
    assert h.labels(h.follow("iam.Role", "Lambda Functions", role)) == ["nightly-report", "orders-api", "secrets-rotator", "thumbnailer"]
    fn = h.item("lambda.Function", "orders-api")
    assert h.labels(h.follow("lambda.Function", "Execution Role", fn)) == ["lambda-exec"]

    profile = h.item("iam.InstanceProfile", "app-server")
    assert h.labels(h.follow("iam.InstanceProfile", "Roles", profile)) == ["app-server"]
    _, instances = h.follow("iam.InstanceProfile", "Instances", profile)
    assert sorted(i["InstanceId"] for i in instances) == sorted(ids["instances"])
    assert h.labels(h.follow("ec2.Instance", "Instance Profile", instances[0])) == ["app-server"]
    assert h.labels(h.follow("iam.Role", "Instance Profiles", h.item("iam.Role", "app-server"))) == ["app-server"]


def test_lookups(iam):
    h, ids = iam
    for value, qname, want in [
        (ids["lambda_role"], "iam.Role", ["lambda-exec"]),
        ("arn:aws:iam::123456789012:user/service/ci-bot", "iam.User", ["ci-bot"]),
        ("arn:aws:iam::123456789012:group/admins", "iam.Group", ["admins"]),
        (ids["table_rw"], "iam.Policy", ["orders-table-rw"]),
        ("arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole", "iam.Policy", ["AWSLambdaBasicExecutionRole"]),
        (ids["profile"], "iam.InstanceProfile", ["app-server"]),
    ]:
        target = h.e.lookup(value)
        assert target.rtype.qname == qname, value
        assert [target.rtype.item_label(i) for i in h.e.fetch(target)] == want, value
