"""ElastiCache through the generic engine: replication groups (cluster mode on
and off) with their shards and nodes, cache clusters, subnet groups, snapshots,
users, and the links to and from EC2, KMS and CloudWatch Logs.

moto doesn't implement parameter groups, user groups, events, service updates,
reserved nodes or serverless caches, so those run against botocore's Stubber,
which also checks each call's parameters and response against the API model."""

import asyncio
import datetime as dt

import boto3
import pytest
from botocore.stub import Stubber

from awsnav.app import AwsNav, ListScreen, PanelScreen
from awsnav.engine import Engine, Target
from awsnav.invoker import Invoker

from test_app import crumbs, open_root, rows, select_row, settle


@pytest.fixture
def h(env):
    engine, ids = env

    class H:
        e = engine

        @staticmethod
        def get(qname):
            return engine.registry.get(qname)

        @staticmethod
        def follow(qname, name, item, ctx=None, e=None):
            e = e or engine
            target = e.follow(H.get(qname).relation(name), item, ctx)
            return target, e.fetch(target)

        @staticmethod
        def labels(target_items):
            target, items = target_items
            return sorted(target.rtype.item_label(i) for i in items)

        @staticmethod
        def panel(qname, item, name="Details"):
            rt = H.get(qname)
            return {v.label: v.value for v in engine.panel(rt, next(p for p in rt.panels if p.name == name), item)}

        @staticmethod
        def one(qname, **params):
            (item,) = engine.fetch(Target(H.get(qname), params))
            return item

        @staticmethod
        def available(qname, name, item, ctx=None):
            rt = H.get(qname)
            return rt.relation(name).available(item, rt.item_id(item), ctx)

    H.ids = ids
    return H


def test_roots(h):
    roots = dict(h.e.roots())
    assert [rt.title for rt in roots["ElastiCache"]] == [
        "Replication Groups", "Cache Clusters", "Serverless Caches", "Subnet Groups", "Parameter Groups",
        "Snapshots", "Users", "User Groups", "Events", "Service Updates", "Reserved Nodes"]


def test_replication_group(h):
    rg_t = h.get("elasticache.ReplicationGroup")
    groups = {g["ReplicationGroupId"]: g for g in h.e.fetch(Target(rg_t))}
    assert set(groups) == {"sessions", "leaderboard"}
    sessions = groups["sessions"]
    assert rg_t.row(sessions)[:8] == ["sessions", "Available", "Redis", "cache.r7g.large", "Disabled", "1", "2", "Enabled"]
    assert rg_t.row(groups["leaderboard"])[:8] == ["leaderboard", "Available", "Valkey", "cache.m7g.large", "Enabled",
                                                   "2", "4", "Disabled"]
    assert ("team", "web") in h.e.tags(rg_t, sessions)

    props = h.panel("elasticache.ReplicationGroup", sessions)
    assert props["Primary Endpoint"].startswith("master.sessions.") and props["Configuration Endpoint"] == "none"
    assert props["Port"] == "6379" and props["KMS Key"] == h.ids["data_key"]
    assert props["Log Delivery"] == "slow-log → cloudwatch-logs"
    lb = h.panel("elasticache.ReplicationGroup", groups["leaderboard"])
    assert lb["Configuration Endpoint"].startswith("clustercfg.leaderboard.") and lb["Primary Endpoint"] == "none"
    assert lb["KMS Key"] == "AWS owned key"

    assert h.labels(h.follow("elasticache.ReplicationGroup", "KMS Key", sessions)) == ["Orders data at rest"]
    assert h.labels(h.follow("elasticache.ReplicationGroup", "Log Groups", sessions)) == ["/elasticache/sessions/slow-log"]
    assert h.labels(h.follow("elasticache.ReplicationGroup", "Cache Clusters", sessions)) == ["sessions-001", "sessions-002"]
    assert h.labels(h.follow("elasticache.ReplicationGroup", "Snapshots", sessions)) == ["sessions-before-upgrade"]
    for name in ("KMS Key", "Log Groups", "User Groups"):  # nothing to follow
        assert not h.available("elasticache.ReplicationGroup", name, groups["leaderboard"]), name
    target, _ = h.e.follow(rg_t.relation("Events"), sessions), None
    assert target.params == {"SourceIdentifier": "sessions", "SourceType": "replication-group"}


def test_nodes_and_shards(h):
    sessions = h.one("elasticache.ReplicationGroup", ReplicationGroupId="sessions")
    target, members = h.follow("elasticache.ReplicationGroup", "Nodes", sessions)
    member_t = h.get("elasticache.Member")
    assert [member_t.row(m)[:3] for m in members] == [["sessions-001", "Primary", "us-east-1a"],
                                                      ["sessions-002", "Replica", "us-east-1b"]]
    _, (cluster,) = h.follow("elasticache.Member", "Cluster", members[1], target.params)
    assert cluster["ReplicationGroupId"] == "sessions"

    lb = h.one("elasticache.ReplicationGroup", ReplicationGroupId="leaderboard")
    target, shards = h.follow("elasticache.ReplicationGroup", "Shards", lb)
    assert [(s["NodeGroupId"], s["Slots"]) for s in shards] == [("0001", "0-5461"), ("0002", "5462-10922")]
    nodes = h.labels(h.follow("elasticache.Shard", "Nodes", shards[1], target.params))
    assert nodes == ["leaderboard-0002-001", "leaderboard-0002-002"]
    assert h.labels(h.follow("elasticache.Shard", "Replication Group", shards[1], target.params)) == ["leaderboard"]


def test_memcached_cluster(h):
    cluster_t = h.get("elasticache.CacheCluster")
    assert len(h.e.fetch(Target(cluster_t))) == 7  # 2 + 4 replication group members, 1 Memcached
    catalog = h.one("elasticache.CacheCluster", CacheClusterId="catalog")
    assert cluster_t.row(catalog)[:6] == ["catalog", "Available", "Memcached", "1.6.22", "cache.t4g.small", "3"]
    assert ("team", "catalog") in h.e.tags(cluster_t, catalog)

    target, nodes = h.follow("elasticache.CacheCluster", "Nodes", catalog)
    assert target.params == {"CacheClusterId": "catalog", "ShowCacheNodeInfo": True}
    assert [n["CacheNodeId"] for n in nodes] == ["0001", "0002", "0003"]
    assert h.get("elasticache.CacheNode").row(nodes[0])[3].startswith("catalog.0001.")
    assert h.labels(h.follow("elasticache.CacheNode", "Cluster", nodes[0], target.params)) == ["catalog"]

    props = h.panel("elasticache.CacheCluster", catalog)
    assert props["Configuration Endpoint"].startswith("catalog.cfg.") and props["Engine"] == "memcached 1.6.22"
    assert props["Security Groups"] == h.ids["app_sg"]

    assert h.labels(h.follow("elasticache.CacheCluster", "Security Groups", catalog)) == ["app"]
    assert h.labels(h.follow("elasticache.CacheCluster", "Subnet Group", catalog)) == ["prod-cache"]
    assert not h.available("elasticache.CacheCluster", "Replication Group", catalog)
    member = h.one("elasticache.CacheCluster", CacheClusterId="leaderboard-0001-002")
    assert h.labels(h.follow("elasticache.CacheCluster", "Replication Group", member)) == ["leaderboard"]


def test_subnet_group_and_ec2_links(h):
    group = h.one("elasticache.SubnetGroup", CacheSubnetGroupName="prod-cache")
    assert group["ARN"] == h.ids["cache_subnet_group"]
    assert h.labels(h.follow("elasticache.SubnetGroup", "VPC", group)) == ["prod"]
    assert h.labels(h.follow("elasticache.SubnetGroup", "Subnets", group)) == ["prod-public-a", "prod-public-b"]
    assert len(h.follow("elasticache.SubnetGroup", "Cache Clusters", group)[1]) == 7

    vpc = h.one("ec2.Vpc", VpcIds=[h.ids["vpc"]])
    assert h.labels(h.follow("ec2.Vpc", "Cache Subnet Groups", vpc)) == ["prod-cache"]
    subnet = h.one("ec2.Subnet", SubnetIds=[h.ids["subnets"][1]])
    assert h.labels(h.follow("ec2.Subnet", "Cache Subnet Groups", subnet)) == ["prod-cache"]
    app_sg = h.one("ec2.SecurityGroup", GroupIds=[h.ids["app_sg"]])
    assert len(h.follow("ec2.SecurityGroup", "Cache Clusters", app_sg)[1]) == 7
    web_sg = h.one("ec2.SecurityGroup", GroupIds=[h.ids["web_sg"]])
    assert h.follow("ec2.SecurityGroup", "Cache Clusters", web_sg)[1] == []


def test_kms_key_links_back(h):
    key = h.one("kms.KeyDetail", KeyId=h.ids["data_key"])
    assert h.labels(h.follow("kms.KeyDetail", "ElastiCache Groups", key)) == ["sessions"]


def test_snapshot(h):
    snap_t = h.get("elasticache.Snapshot")
    (snap,) = h.e.fetch(Target(snap_t))
    assert snap_t.row(snap)[:5] == ["sessions-before-upgrade", "sessions", "Manual", "Available", "redis 7.1"]
    assert ("reason", "upgrade") in h.e.tags(snap_t, snap)
    assert h.labels(h.follow("elasticache.Snapshot", "Replication Group", snap)) == ["sessions"]
    assert h.labels(h.follow("elasticache.Snapshot", "Subnet Group", snap)) == ["prod-cache"]
    assert not h.available("elasticache.Snapshot", "Cache Cluster", snap)


def test_users(h):
    user_t = h.get("elasticache.User")
    users = {u["UserId"]: u for u in h.e.fetch(Target(user_t))}
    assert set(users) == {"default", "orders-app"}
    assert user_t.row(users["orders-app"])[:6] == ["orders-app", "orders-app", "Redis", "Active", "password",
                                                   "on ~orders:* +@read +@write"]
    assert not h.available("elasticache.User", "User Groups", users["orders-app"])


def test_lookups(h):
    for value, qname, want in [
        (h.ids["cache_rg"], "elasticache.ReplicationGroup", ["sessions"]),
        (h.ids["cache_cluster"], "elasticache.CacheCluster", ["catalog"]),
        (h.ids["cache_subnet_group"], "elasticache.SubnetGroup", ["prod-cache"]),
        (h.ids["cache_snapshot"], "elasticache.Snapshot", ["sessions-before-upgrade"]),
        (h.ids["cache_user"], "elasticache.User", ["orders-app"]),
    ]:
        target = h.e.lookup(value)
        assert target.rtype.qname == qname, value
        assert [target.rtype.item_label(i) for i in h.e.fetch(target)] == want, value


# -- operations moto doesn't implement: botocore Stubber --------------------

ARN = "arn:aws:elasticache:us-east-1:123456789012"
NOW = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)


@pytest.fixture
def stub(env):
    engine, _ = env
    invoker = Invoker(boto3.Session(region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x"))
    stubber = Stubber(invoker.client("elasticache"))
    with stubber:
        yield Engine(engine.registry, invoker), stubber
    stubber.assert_no_pending_responses()


def test_parameter_group_and_parameters(h, stub):
    e, s = stub
    s.add_response("describe_cache_parameter_groups", {"CacheParameterGroups": [{
        "CacheParameterGroupName": "sessions-redis7", "CacheParameterGroupFamily": "redis7",
        "Description": "Session tuning", "IsGlobal": False, "ARN": f"{ARN}:parametergroup:sessions-redis7"}]},
        {"CacheParameterGroupName": "sessions-redis7"})
    s.add_response("describe_cache_parameters", {"Parameters": [{
        "ParameterName": "maxmemory-policy", "ParameterValue": "volatile-lru", "DataType": "string",
        "AllowedValues": "volatile-lru,allkeys-lru", "IsModifiable": True, "ChangeType": "immediate",
        "Source": "user"}]}, {"CacheParameterGroupName": "sessions-redis7"})

    target = e.lookup(f"{ARN}:parametergroup:sessions-redis7")
    assert target.rtype.qname == "elasticache.ParameterGroup"
    (group,) = e.fetch(target)
    pg_t = h.get("elasticache.ParameterGroup")
    assert pg_t.enter == "Parameters" and pg_t.row(group) == ["sessions-redis7", "redis7", "no", "Session tuning"]
    _, (param,) = h.follow("elasticache.ParameterGroup", "Parameters", group, e=e)
    assert h.get("elasticache.Parameter").row(param)[:3] == ["maxmemory-policy", "volatile-lru", "volatile-lru,allkeys-lru"]

    cluster = {"CacheClusterId": "c1", "CacheParameterGroup": {"CacheParameterGroupName": "sessions-redis7"}}
    target = e.follow(h.get("elasticache.CacheCluster").relation("Parameter Group"), cluster)
    assert target.params == {"CacheParameterGroupName": "sessions-redis7"}


def test_user_group(h, stub):
    e, s = stub
    s.add_response("describe_user_groups", {"UserGroups": [{
        "UserGroupId": "orders", "Status": "active", "Engine": "redis", "UserIds": ["default", "orders-app"],
        "ReplicationGroups": ["sessions"], "ServerlessCaches": [], "ARN": f"{ARN}:usergroup:orders"}]},
        {"UserGroupId": "orders"})
    (group,) = e.fetch(e.lookup(f"{ARN}:usergroup:orders"))
    assert h.get("elasticache.UserGroup").enter == "Users"
    # The users and replication groups themselves come from moto.
    assert h.labels(h.follow("elasticache.UserGroup", "Users", group)) == ["default", "orders-app"]
    assert h.labels(h.follow("elasticache.UserGroup", "Replication Groups", group)) == ["sessions"]
    assert not h.available("elasticache.UserGroup", "Serverless Caches", group)
    user = {"UserId": "orders-app", "UserGroupIds": ["orders"]}
    assert h.e.follow(h.get("elasticache.User").relation("User Groups"), user).match == {"UserGroupId": ["orders"]}


def test_events(h, stub):
    e, s = stub
    events = [
        {"SourceIdentifier": "sessions", "SourceType": "replication-group", "Message": "Failover complete", "Date": NOW},
        {"SourceIdentifier": "catalog", "SourceType": "cache-cluster", "Message": "Node 0002 replaced", "Date": NOW},
    ]
    s.add_response("describe_events", {"Events": events}, {"Duration": 20160})
    s.add_response("describe_events", {"Events": events[1:]},
                   {"Duration": 20160, "SourceIdentifier": "catalog", "SourceType": "cache-cluster"})
    event_t = h.get("elasticache.Event")
    rg_event, cluster_event = e.fetch(Target(event_t))
    assert event_t.row(rg_event)[1:] == ["sessions", "replication-group", "Failover complete"]
    assert h.available("elasticache.Event", "Replication Group", rg_event)
    assert not h.available("elasticache.Event", "Cache Cluster", rg_event)
    assert h.labels(h.follow("elasticache.Event", "Cache Cluster", cluster_event)) == ["catalog"]
    assert h.labels(h.follow("elasticache.CacheCluster", "Events", {"CacheClusterId": "catalog"}, e=e)) == [
        "Node 0002 replaced"]


def test_service_updates_and_actions(h, stub):
    e, s = stub
    s.add_response("describe_service_updates", {"ServiceUpdates": [{
        "ServiceUpdateName": "elc-20261101-001", "ServiceUpdateSeverity": "important",
        "ServiceUpdateStatus": "available", "ServiceUpdateType": "security-update", "Engine": "redis",
        "EngineVersion": "7.1", "ServiceUpdateDescription": "Security patch", "AutoUpdateAfterRecommendedApplyByDate": True,
        "ServiceUpdateReleaseDate": NOW}]}, {})
    action = {"ServiceUpdateName": "elc-20261101-001", "ReplicationGroupId": "sessions",
              "UpdateActionStatus": "not-applied", "ServiceUpdateSeverity": "important", "NodesUpdated": "0/2"}
    s.add_response("describe_update_actions", {"UpdateActions": [action]}, {"ServiceUpdateName": "elc-20261101-001"})
    s.add_response("describe_update_actions", {"UpdateActions": [action]}, {"ReplicationGroupIds": ["sessions"]})

    su_t = h.get("elasticache.ServiceUpdate")
    (update,) = e.fetch(Target(su_t))
    assert su_t.row(update)[:5] == ["elc-20261101-001", "redis 7.1", "Security Update", "Important", "Available"]
    assert e.document(su_t, su_t.documents[0], update).text == "Security patch"
    _, (act,) = h.follow("elasticache.ServiceUpdate", "Update Actions", update, e=e)
    assert h.get("elasticache.UpdateAction").row(act)[:5] == ["elc-20261101-001", "sessions", "Not Applied",
                                                              "Important", "0/2"]
    assert h.labels(h.follow("elasticache.UpdateAction", "Replication Group", act)) == ["sessions"]
    assert not h.available("elasticache.UpdateAction", "Cache Cluster", act)
    sessions = h.one("elasticache.ReplicationGroup", ReplicationGroupId="sessions")
    assert len(h.follow("elasticache.ReplicationGroup", "Update Actions", sessions, e=e)[1]) == 1


def test_reserved_node_tags(h, stub):
    e, s = stub
    arn = f"{ARN}:reserved-instance:ri-2026"
    s.add_response("describe_reserved_cache_nodes", {"ReservedCacheNodes": [{
        "ReservedCacheNodeId": "ri-2026", "CacheNodeType": "cache.r7g.large", "CacheNodeCount": 2,
        "ProductDescription": "redis", "OfferingType": "No Upfront", "State": "active", "StartTime": NOW,
        "Duration": 31536000, "ReservationARN": arn}]}, {})
    s.add_response("list_tags_for_resource", {"TagList": [{"Key": "budget", "Value": "web"}]}, {"ResourceName": arn})
    rn_t = h.get("elasticache.ReservedNode")
    (node,) = e.fetch(Target(rn_t))
    assert rn_t.row(node)[:6] == ["ri-2026", "No Upfront", "redis", "cache.r7g.large", "2", "Active"]
    assert e.tags(rn_t, node) == [("budget", "web")]


def test_serverless_cache(h, stub):
    e, s = stub
    cache = {"ServerlessCacheName": "carts", "Status": "available", "Engine": "valkey", "FullEngineVersion": "8.0",
             "Endpoint": {"Address": "carts-abc.serverless.use1.cache.amazonaws.com", "Port": 6379},
             "CacheUsageLimits": {"DataStorage": {"Maximum": 10, "Unit": "GB"}},
             "SecurityGroupIds": [h.ids["app_sg"]], "SubnetIds": h.ids["subnets"], "KmsKeyId": h.ids["data_key"],
             "ARN": f"{ARN}:serverlesscache:carts"}
    s.add_response("describe_serverless_caches", {"ServerlessCaches": [cache]}, {"ServerlessCacheName": "carts"})
    s.add_response("describe_serverless_caches", {"ServerlessCaches": [cache]}, {})

    sc_t = h.get("elasticache.ServerlessCache")
    (carts,) = e.fetch(e.lookup(cache["ARN"]))
    assert sc_t.row(carts)[:6] == ["carts", "Available", "Valkey", "8.0", cache["Endpoint"]["Address"], "10"]
    assert h.labels(h.follow("elasticache.ServerlessCache", "Security Groups", carts)) == ["app"]
    assert h.labels(h.follow("elasticache.ServerlessCache", "Subnets", carts)) == ["prod-public-a", "prod-public-b"]
    assert h.labels(h.follow("elasticache.ServerlessCache", "KMS Key", carts)) == ["Orders data at rest"]
    assert not h.available("elasticache.ServerlessCache", "User Group", carts)
    app_sg = h.one("ec2.SecurityGroup", GroupIds=[h.ids["app_sg"]])
    assert h.labels(h.follow("ec2.SecurityGroup", "Serverless Caches", app_sg, e=e)) == ["carts"]


def test_tui_group_to_node_cluster(env):
    engine, _ = env

    async def main():
        app = AwsNav(engine, "demo")
        async with app.run_test(size=(180, 50)) as pilot:
            await open_root(pilot, "elasticache.ReplicationGroup")
            assert rows(app) == 2
            select_row(app, 0, "sessions")
            await pilot.press("c")  # Details panel
            await settle(pilot, lambda: isinstance(app.screen, PanelScreen))
            await pilot.press("escape")
            await settle(pilot, lambda: isinstance(app.screen, ListScreen) and crumbs(app).endswith("Replication Groups"))
            await pilot.press("enter")  # `enter: Nodes`
            await settle(pilot, lambda: crumbs(app).endswith("sessions › Nodes") and rows(app) == 2)
            await pilot.press("enter")  # `enter: Cluster`
            await settle(pilot, lambda: crumbs(app).endswith("Cluster") and rows(app) == 1)
            await pilot.press("G")  # Security Groups
            await settle(pilot, lambda: crumbs(app).endswith("Security Groups") and rows(app) == 1)

    asyncio.run(main())
