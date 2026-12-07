"""Drive the real TUI with key presses against the moto environment."""

import asyncio
import json

from textual.widgets import DataTable, OptionList, Tree

from awsnav.app import AwsNav, DetailScreen, ListScreen, TagsScreen, DocumentScreen, Crumbs


async def settle(pilot, cond, timeout=5.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not cond():
        if loop.time() > end:
            raise AssertionError("condition not met; screen=" + type(pilot.app.screen).__name__)
        await pilot.pause(0.05)


def rows(app):
    return app.screen.query_one(DataTable).row_count


def crumbs(app):
    return str(app.screen.query_one(Crumbs).render())


async def open_root(pilot, qname):
    ol = pilot.app.screen.query_one(OptionList)
    ol.focus()
    ol.highlighted = next(i for i in range(ol.option_count) if ol.get_option_at_index(i).id == qname)
    await pilot.press("enter")
    await settle(pilot, lambda: isinstance(pilot.app.screen, ListScreen) and rows(pilot.app) > 0)


def run(env, scenario):
    engine, ids = env

    async def main():
        app = AwsNav(engine, "demo")
        async with app.run_test(size=(180, 50)) as pilot:
            await scenario(pilot, ids)

    asyncio.run(main())


def test_walk_lb_to_instance_by_keys(env):
    async def scenario(pilot, ids):
        app = pilot.app
        await open_root(pilot, "elbv2.LoadBalancer")
        assert rows(app) == 1

        await pilot.press("L")  # Listeners (key from spec)
        await settle(pilot, lambda: "Listeners" in crumbs(app) and rows(app) == 2)  # HTTP:80, HTTPS:443
        assert "prod-web › Listeners" in crumbs(app)

        await pilot.press("T")  # Target Groups
        await settle(pilot, lambda: crumbs(app).endswith("Target Groups") and rows(app) == 1)
        await pilot.press("H")  # Targets
        await settle(pilot, lambda: crumbs(app).endswith("Targets") and rows(app) == 2)
        await pilot.press("i")  # Instance (relation with a `when` guard)
        await settle(pilot, lambda: crumbs(app).endswith("Instance") and rows(app) == 1)

        await pilot.press("enter")
        await settle(pilot, lambda: isinstance(app.screen, DetailScreen))
        await pilot.press("t")
        await settle(pilot, lambda: isinstance(app.screen, TagsScreen) and rows(app) == 2)

        for _ in range(7):
            await pilot.press("escape")
        await settle(pilot, lambda: type(app.screen).__name__ == "HomeScreen")

    run(env, scenario)


def test_unavailable_relation_is_disabled(env):
    async def scenario(pilot, ids):
        app = pilot.app
        await open_root(pilot, "ec2.SecurityGroup")
        table = app.screen.query_one(DataTable)
        web_row = next(i for i in range(table.row_count) if table.get_row_at(i)[0] == ids["web_sg"])
        table.move_cursor(row=web_row)
        await pilot.press("R")  # Rules
        await settle(pilot, lambda: crumbs(app).endswith("Rules") and rows(app) > 0)
        table = app.screen.query_one(DataTable)
        cidr_row = next(i for i in range(table.row_count) if table.get_row_at(i)[5] == "0.0.0.0/0")
        table.move_cursor(row=cidr_row)
        await pilot.pause()
        assert app.screen.check_action("relation", ("Referenced Group",)) is None
        before = app.screen
        await pilot.press("p")
        await pilot.pause(0.2)
        assert app.screen is before

    run(env, scenario)


def test_filter(env):
    async def scenario(pilot, ids):
        app = pilot.app
        await open_root(pilot, "ec2.Instance")
        assert rows(app) == 2
        await pilot.press("slash", *"app-2")
        await settle(pilot, lambda: rows(app) == 1)
        await pilot.press("escape")
        await settle(pilot, lambda: rows(app) == 2)

    run(env, scenario)


def test_jump_and_auto_link(env):
    async def scenario(pilot, ids):
        app = pilot.app
        await pilot.press("colon", *ids["instances"][0], "enter")
        await settle(pilot, lambda: isinstance(app.screen, DetailScreen))
        assert app.screen.item["InstanceId"] == ids["instances"][0]

        # SubnetId isn't a declared relation from the detail tree, but it's a known
        # ID pattern, so it's a link.
        tree = app.screen.query_one(Tree)
        node = next(n for n in _walk(tree.root) if n.data == app.screen.item["SubnetId"])
        tree.focus()
        tree.select_node(node)
        await settle(pilot, lambda: isinstance(app.screen, DetailScreen) and "SubnetId" in app.screen.item
                     and "InstanceId" not in app.screen.item)
        assert app.screen.item["SubnetId"] in ids["subnets"]

    run(env, scenario)


def test_vim_motions(env):
    async def scenario(pilot, ids):
        app = pilot.app
        await open_root(pilot, "elbv2.LoadBalancer")
        await pilot.press("L")  # Listeners
        await settle(pilot, lambda: crumbs(app).endswith("Listeners") and rows(app) == 2)
        table = app.screen.query_one(DataTable)
        await pilot.press("j")
        assert table.cursor_row == 1
        await pilot.press("k")
        assert table.cursor_row == 0

        await pilot.press("h", "l")  # pan only: no navigation
        assert crumbs(app).endswith("Listeners")
        await pilot.press("escape")
        await settle(pilot, lambda: crumbs(app).endswith("Load Balancers"))
        await pilot.press("enter")  # detail view (no `enter` relation)
        await settle(pilot, lambda: isinstance(app.screen, DetailScreen))

        tree = app.screen.query_one(Tree)
        tree.focus()
        top = next(n for n in tree.root.children if n.allow_expand and n.is_expanded)
        tree.move_cursor(top)
        await pilot.press("h", "l")  # no collapse, no leaving the screen
        assert top.is_expanded and tree.cursor_node is top
        assert isinstance(app.screen, DetailScreen)
        await pilot.press("escape", "escape")
        await settle(pilot, lambda: type(app.screen).__name__ == "HomeScreen")
        home = app.screen.query_one(OptionList)
        before = home.highlighted
        await pilot.press("j")
        assert home.highlighted != before

    run(env, scenario)


def test_document_view(env):
    async def scenario(pilot, ids):
        app = pilot.app
        await open_root(pilot, "ec2.Instance")
        await pilot.press("u")  # User Data document
        await settle(pilot, lambda: isinstance(app.screen, DocumentScreen) and app.screen.text is not None)
        assert app.screen.text.startswith("#!/bin/bash") and "nginx" in app.screen.text

        await pilot.press("escape", "enter", "y")  # back, detail, raw JSON
        await settle(pilot, lambda: isinstance(app.screen, DocumentScreen) and app.screen.text is not None)
        assert json.loads(app.screen.text)["InstanceId"] in ids["instances"]

    run(env, scenario)


def _walk(node):
    yield node
    for c in node.children:
        yield from _walk(c)


# -- S3 -------------------------------------------------------------------------

from textual.widgets import TextArea  # noqa: E402

from awsnav.app import PanelScreen  # noqa: E402


def select_row(app, col, value):
    table = app.screen.query_one(DataTable)
    table.move_cursor(row=next(i for i in range(table.row_count) if str(table.get_row_at(i)[col]) == value))


def test_s3_browse_bucket_folder_object(env):
    async def scenario(pilot, ids):
        app = pilot.app
        await open_root(pilot, "s3.Bucket")
        select_row(app, 0, ids["assets"])
        await pilot.press("enter")  # `enter: Objects`
        await settle(pilot, lambda: crumbs(app).endswith(f"{ids['assets']} › Objects") and rows(app) >= 8)

        select_row(app, 0, "config/")
        # Folder rows have no Key: contents/metadata/tags are greyed out, detail still works.
        assert app.screen.check_action("document", ("Contents",)) is None
        assert app.screen.check_action("panel", ("Metadata",)) is None
        assert app.screen.check_action("tags", ()) is None
        await pilot.press("enter")  # `Open`, crumb: item
        await settle(pilot, lambda: crumbs(app).endswith("Objects › config/") and rows(app) == 1)

        await pilot.press("v")  # Contents of app.json (via $ctx.Bucket)
        await settle(pilot, lambda: isinstance(app.screen, DocumentScreen) and app.screen.text)
        assert app.screen.query_one(TextArea).language == "json"
        assert '"version": 2' in app.screen.text
        await pilot.press("escape", "m")  # Metadata panel
        await settle(pilot, lambda: isinstance(app.screen, PanelScreen) and app.screen.values)
        assert app.screen.values["Content Type"] == "application/json"
        await pilot.press("escape", "t")
        await settle(pilot, lambda: isinstance(app.screen, TagsScreen) and rows(app) == 2)
        await pilot.press("escape", "V")  # Versions
        await settle(pilot, lambda: crumbs(app).endswith("app.json › Versions") and rows(app) == 2)
        await pilot.press("enter")  # versions have no `enter` relation => detail
        await settle(pilot, lambda: isinstance(app.screen, DetailScreen))

    run(env, scenario)


def test_s3_bucket_panels_and_documents(env):
    async def scenario(pilot, ids):
        app = pilot.app
        await open_root(pilot, "s3.Bucket")
        select_row(app, 0, ids["assets"])
        await pilot.press("P")
        await settle(pilot, lambda: isinstance(app.screen, PanelScreen) and app.screen.values)
        assert app.screen.values["Versioning"] == "Enabled"
        await pilot.press("escape", "p")  # bucket policy
        await settle(pilot, lambda: isinstance(app.screen, DocumentScreen) and app.screen.text)
        assert app.screen.query_one(TextArea).language == "json"
        await pilot.press("escape", "d")  # detail (Enter is taken by `enter: Objects`)
        await settle(pilot, lambda: isinstance(app.screen, DetailScreen))
        await pilot.press("escape")

        select_row(app, 0, ids["logs"])
        await pilot.press("c")  # CORS rules: NoSuchCORSConfiguration => empty table
        await settle(pilot, lambda: crumbs(app).endswith("CORS Rules") and not app.screen.query_one(DataTable).loading)
        assert rows(app) == 0

    run(env, scenario)


def test_s3_jump_and_truncated_document(env):
    async def scenario(pilot, ids):
        app = pilot.app
        await pilot.press("colon", *f"s3://{ids['assets']}", "enter")  # a bucket => its objects
        await settle(pilot, lambda: crumbs(app).endswith("Objects") and rows(app) >= 8)

        await pilot.press("colon", *f"s3://{ids['assets']}/logs/huge.log", "enter")
        await settle(pilot, lambda: isinstance(app.screen, DetailScreen))
        await pilot.press("v")
        await settle(pilot, lambda: isinstance(app.screen, DocumentScreen) and app.screen.text)
        assert "Showing the first 1.0 MiB" in str(app.screen.query_one("#note").render())

    run(env, scenario)


# -- Lambda / Logs ----------------------------------------------------------------


def test_lambda_function_to_logs(env):
    async def scenario(pilot, ids):
        app = pilot.app
        await open_root(pilot, "lambda.Function")
        select_row(app, 0, "thumbnailer")
        await pilot.pause()
        # not in a VPC: the EC2 links are greyed out
        for name in ("VPC", "Subnets", "Security Groups"):
            assert app.screen.check_action("relation", (name,)) is None
        select_row(app, 0, "orders-api")
        await pilot.pause()
        assert app.screen.check_action("relation", ("VPC",)) is True

        await pilot.press("c")  # Configuration panel
        await settle(pilot, lambda: isinstance(app.screen, PanelScreen) and app.screen.values)
        assert app.screen.values["Reserved Concurrency"] == "50"
        await pilot.press("escape", "L")  # Log Streams, newest first
        await settle(pilot, lambda: crumbs(app).endswith("orders-api › Log Streams") and rows(app) == 2)
        await pilot.press("enter")  # `enter: Log` opens the log text
        await settle(pilot, lambda: isinstance(app.screen, DocumentScreen) and app.screen.text)
        assert "DynamoDB throttled" in app.screen.text
        assert crumbs(app).endswith("Log Streams › 2026/12/05/[2]c9f0f895 › Log")
        await pilot.press("escape", "e")  # Events table
        await settle(pilot, lambda: crumbs(app).endswith("Events") and rows(app) == 3)

    run(env, scenario)


def test_lambda_alias_and_security_group(env):
    async def scenario(pilot, ids):
        app = pilot.app
        await open_root(pilot, "lambda.Function")
        select_row(app, 0, "orders-api")
        await pilot.press("A")
        await settle(pilot, lambda: crumbs(app).endswith("Aliases") and rows(app) == 2)
        select_row(app, 0, "live")
        await pilot.press("V")  # alias -> its version, via $ctx.FunctionName
        await settle(pilot, lambda: crumbs(app).endswith("live › Version") and rows(app) == 1)
        await pilot.press("escape", "escape", "G")  # function -> security group
        await settle(pilot, lambda: crumbs(app).endswith("Security Groups") and rows(app) == 1)
        await pilot.press("f")  # ... and back to the functions using it
        await settle(pilot, lambda: crumbs(app).endswith("Lambda Functions") and rows(app) == 1)

    run(env, scenario)


def test_log_groups_root(env):
    async def scenario(pilot, ids):
        app = pilot.app
        await open_root(pilot, "logs.LogGroup")
        assert rows(app) == 4  # /ecs/web, /elasticache/sessions/slow-log, 2 Lambda groups
        select_row(app, 0, "/ecs/web")
        await pilot.press("enter")  # `enter: Streams`
        await settle(pilot, lambda: crumbs(app).endswith("/ecs/web › Streams") and rows(app) == 1)

    run(env, scenario)


def test_iam_role_to_policy_document(env):
    async def scenario(pilot, ids):
        app = pilot.app
        await open_root(pilot, "iam.Role")
        select_row(app, 0, "lambda-exec")
        await pilot.press("a")  # Trust Policy
        await settle(pilot, lambda: isinstance(app.screen, DocumentScreen) and app.screen.text)
        assert json.loads(app.screen.text)["Statement"][0]["Principal"]["Service"] == "lambda.amazonaws.com"
        await pilot.press("escape", "P")  # Attached Policies
        await settle(pilot, lambda: crumbs(app).endswith("lambda-exec › Attached Policies") and rows(app) == 2)
        select_row(app, 0, "orders-table-rw")
        await pilot.press("enter")  # `enter: Policy`
        await settle(pilot, lambda: crumbs(app).endswith("orders-table-rw › Policy") and rows(app) == 1)
        await pilot.press("enter")  # `enter: Document` (the default version)
        await settle(pilot, lambda: isinstance(app.screen, DocumentScreen) and app.screen.text)
        assert "dynamodb:Query" in app.screen.text
        await pilot.press("escape", "e")  # Attached To
        await settle(pilot, lambda: crumbs(app).endswith("Attached To") and rows(app) == 2)
        select_row(app, 1, "developers")
        await pilot.pause()
        assert app.screen.check_action("relation", ("Role",)) is None  # a group row: Role is greyed out
        await pilot.press("G")
        await settle(pilot, lambda: crumbs(app).endswith("developers › Group") and rows(app) == 1)
        await pilot.press("u")  # members
        await settle(pilot, lambda: crumbs(app).endswith("Users") and rows(app) == 2)

    run(env, scenario)
