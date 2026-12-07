"""ECS through the generic engine: ARN-only list calls expanded by the
`describe:` step, task definitions reached every way, and the links out to
ELB, EC2, IAM and CloudWatch Logs."""

import asyncio
import json

import pytest

from awsnav.app import AwsNav, DocumentScreen, ListScreen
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
        def item(qname, label, target=None):
            rt = H.get(qname)
            return next(i for i in engine.fetch(target or Target(rt)) if rt.item_label(i) == label)

        @staticmethod
        def follow(qname, name, item, ctx=None):
            target = engine.follow(H.get(qname).relation(name), item, ctx)
            return target, engine.fetch(target)

        @staticmethod
        def labels(target_items):
            target, items = target_items
            return sorted(target.rtype.item_label(i) for i in items)

        @staticmethod
        def available(qname, name, item):
            rt = H.get(qname)
            return rt.relation(name).available(item, rt.item_id(item))

    H.ids = ids
    return H


@pytest.fixture
def prod(h):
    return h.item("ecs.Cluster", "prod")


def test_roots(h):
    roots = dict(h.e.roots())
    assert [rt.title for rt in roots["ECS"]] == ["Clusters", "Task Definitions"]


def test_clusters_are_described(h, prod):
    cluster_t = h.get("ecs.Cluster")
    assert sorted(cluster_t.item_label(c) for c in h.e.fetch(Target(cluster_t))) == ["prod", "staging"]
    assert prod["clusterArn"] == h.ids["cluster"]  # a full record, not a bare ARN
    assert dict(zip(cluster_t.columns, cluster_t.row(prod)))["Container Insights"] == "enabled"
    assert h.e.tags(cluster_t, prod) == [("env", "prod")]  # key/value reshaped
    assert cluster_t.enter == "Services"


def test_empty_cluster_makes_no_describe_call(h):
    staging = h.item("ecs.Cluster", "staging")
    assert h.follow("ecs.Cluster", "Services", staging)[1] == []  # DescribeServices rejects []


def test_services(h, prod):
    assert h.labels(h.follow("ecs.Cluster", "Services", prod)) == ["web", "worker"]
    web = h.item("ecs.Service", "web", h.e.follow(h.get("ecs.Cluster").relation("Services"), prod))
    row = dict(zip(h.get("ecs.Service").columns, h.get("ecs.Service").row(web)))
    assert row["Task Definition"] == "web:2" and row["Launch Type"] == "FARGATE"
    assert ("team", "web") in h.e.tags(h.get("ecs.Service"), web)

    tasks = h.follow("ecs.Service", "Tasks", web)[1]
    assert len(tasks) == 2 and {t["group"] for t in tasks} == {"service:web"}
    assert h.labels(h.follow("ecs.Service", "Task Definition", web)) == ["web:2"]
    assert h.labels(h.follow("ecs.Service", "Target Groups", web)) == ["app"]
    assert len(h.follow("ecs.Service", "Subnets", web)[1]) == 2
    assert h.labels(h.follow("ecs.Service", "Security Groups", web)) == ["app"]
    assert h.labels(h.follow("ecs.Service", "Cluster", web)) == ["prod"]
    _, (dep,) = h.follow("ecs.Service", "Deployments", web)
    assert dep["status"] == "PRIMARY"
    assert not h.available("ecs.Service", "Service Role", web)  # service-linked role

    worker = h.item("ecs.Service", "worker", h.e.follow(h.get("ecs.Cluster").relation("Services"), prod))
    assert not h.available("ecs.Service", "Subnets", worker)  # bridge mode
    assert not h.available("ecs.Service", "Target Groups", worker)


def test_tasks(h, prod):
    tasks = h.follow("ecs.Cluster", "Tasks", prod)[1]
    by_group = {}
    for t in tasks:
        by_group.setdefault(t["group"], []).append(t)
    assert {g: len(v) for g, v in by_group.items()} == {"service:web": 2, "service:worker": 1, "family:web-worker": 1}

    web_task = by_group["service:web"][0]
    assert h.labels(h.follow("ecs.Task", "Service", web_task)) == ["web"]
    assert h.labels(h.follow("ecs.Task", "Containers", web_task)) == ["nginx"]
    assert h.labels(h.follow("ecs.Task", "Subnet", web_task)) != []  # from the ENI attachment
    assert not h.available("ecs.Task", "Container Instance", web_task)  # Fargate

    oneoff = by_group["family:web-worker"][0]
    assert not h.available("ecs.Task", "Service", oneoff)
    assert not h.available("ecs.Task", "Subnet", oneoff)
    _, (ci,) = h.follow("ecs.Task", "Container Instance", oneoff)
    assert ci["containerInstanceArn"] == h.ids["container_instance"]


def test_container_instance(h, prod):
    target, (ci,) = h.follow("ecs.Cluster", "Container Instances", prod)
    assert h.labels(h.follow("ecs.ContainerInstance", "EC2 Instance", ci)) == ["app-1"]
    # Not fetched: moto's ListTasks(containerInstance=...) crashes on clusters with Fargate tasks.
    tasks = h.e.follow(h.get("ecs.ContainerInstance").relation("Tasks"), ci, target.params)
    assert tasks.params == {"cluster": prod["clusterArn"], "containerInstance": ci["containerInstanceArn"]}


def test_task_definitions(h):
    fam = h.item("ecs.TaskDefinitionFamily", "web")
    # familyPrefix "web" also lists web-worker; the match drops it
    target, revs = h.follow("ecs.TaskDefinitionFamily", "Revisions", fam)
    assert sorted(r["revision"] for r in revs) == ["1", "2"]
    assert {r["family"] for r in revs} == {"web"}
    assert h.get("ecs.TaskDefinition").enter == "Definition"

    rev2 = next(r for r in revs if r["revision"] == "2")
    _, (detail,) = h.follow("ecs.TaskDefinition", "Definition", rev2, target.params)
    detail_t = h.get("ecs.TaskDefinitionDetail")
    assert detail_t.item_label(detail) == "web:2"
    assert h.labels(h.follow("ecs.TaskDefinitionDetail", "Task Role", detail)) == ["web-task"]
    assert h.labels(h.follow("ecs.TaskDefinitionDetail", "Execution Role", detail)) == ["ecs-task-execution"]
    assert h.labels(h.follow("ecs.TaskDefinitionDetail", "Log Groups", detail)) == ["/ecs/web"]
    assert h.e.tags(detail_t, detail) == [("team", "web")]

    doc = h.e.document(detail_t, detail_t.documents[0], detail)
    assert json.loads(doc.text)["containerDefinitions"][0]["image"] == "nginx:1.27"

    target, containers = h.follow("ecs.TaskDefinitionDetail", "Container Definitions", detail)
    nginx = next(c for c in containers if c["name"] == "nginx")
    xray = next(c for c in containers if c["name"] == "xray")
    assert h.labels(h.follow("ecs.ContainerDefinition", "Log Streams", nginx, target.params)) == ["web/nginx/1a2b"]
    assert not h.available("ecs.ContainerDefinition", "Log Streams", xray)
    env_doc = h.get("ecs.ContainerDefinition").documents[0]
    assert {"name": "STAGE", "value": "prod"} in json.loads(h.e.document(h.get("ecs.ContainerDefinition"), env_doc, nginx).text)


def test_lookups(h):
    for value, qname, want in [
        (h.ids["cluster"], "ecs.Cluster", ["prod"]),
        (h.ids["web_svc"], "ecs.Service", ["web"]),
        (h.ids["oneoff_task"], "ecs.Task", [h.ids["oneoff_task"].rsplit("/", 1)[1]]),
        (h.ids["web_defs"][0], "ecs.TaskDefinitionDetail", ["web:1"]),
    ]:
        target = h.e.lookup(value)
        assert target.rtype.qname == qname, value
        assert [target.rtype.item_label(i) for i in h.e.fetch(target)] == want, value


def test_describe_batches(env, h, prod, monkeypatch):
    """Two services with batch 1 take two DescribeServices calls."""
    engine, _ = env
    svc_t = h.get("ecs.Service")
    monkeypatch.setattr(svc_t.list.describe, "batch", 1)
    invoker = Invoker(engine.invoker.session)
    calls = []
    real = invoker._call
    monkeypatch.setattr(invoker, "_call", lambda q, p: calls.append((q.op, p)) or real(q, p))
    items = Engine(engine.registry, invoker).fetch(Target(svc_t, {"cluster": prod["clusterArn"]}))
    assert sorted(i["serviceName"] for i in items) == ["web", "worker"]
    described = [p for op, p in calls if op == "DescribeServices"]
    assert len(described) == 2 and all(len(p["services"]) == 1 and p["cluster"] == prod["clusterArn"] for p in described)


def test_tui_cluster_to_task_definition_json(env):
    engine, _ = env

    async def main():
        app = AwsNav(engine, "demo")
        async with app.run_test(size=(180, 50)) as pilot:
            await open_root(pilot, "ecs.Cluster")
            assert rows(app) == 2
            await pilot.press("enter")  # Services (first row is prod)
            await settle(pilot, lambda: crumbs(app).endswith("Services") and rows(app) == 2)
            await pilot.press("D")  # Task Definition
            await settle(pilot, lambda: crumbs(app).endswith("Task Definition") and rows(app) == 1)
            await pilot.press("enter")  # JSON
            await settle(pilot, lambda: isinstance(app.screen, DocumentScreen) and "containerDefinitions" in (app.screen.text or ""))
            await pilot.press("escape")
            await settle(pilot, lambda: isinstance(app.screen, ListScreen) and crumbs(app).endswith("Task Definition"))

    asyncio.run(main())
