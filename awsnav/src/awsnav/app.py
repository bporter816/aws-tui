"""Generic Textual UI. Nothing here knows about any AWS service: every screen
is driven by a ResourceType from the spec, and every key binding for
relations/documents/panels is generated from it.

Screens that show items also carry `ctx`, the parameters of the query the
items came from, so follow-up calls can use it (an S3 object's bucket)."""

from __future__ import annotations

import asyncio
from typing import Any, Callable

from rich.syntax import Syntax
from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.screen import ModalScreen, Screen
from textual.widgets import DataTable, Footer, Input, OptionList, Static, TextArea, Tree
from textual.widgets.option_list import Option
from textual.widgets.tree import TreeNode

from . import expr
from .engine import DocText, Engine, Target
from .spec import Document, Panel, Relation, ResourceType

SEP = " › "


class Crumbs(Static):
    DEFAULT_CSS = """
    Crumbs { dock: top; height: 1; background: $panel; color: $text; padding: 0 1; }
    """

    def __init__(self, crumbs: list[str], context: str) -> None:
        text = Text()
        text.append(context, style="bold")
        text.append("  ")
        for i, c in enumerate(crumbs):
            if i:
                text.append(SEP, style="dim")
            text.append(c, style="bold cyan" if i == len(crumbs) - 1 else "")
        super().__init__(text)


# -- vim motions ----------------------------------------------------------------
# j/k move the cursor; h/l only pan the view left/right (for content wider than
# the screen) and never navigate. Bound on the widgets so they only fire with a
# cursor widget focused, never in an Input. The spec checker reserves these
# letters so per-type keys can't shadow them.

_JK = [Binding("j", "cursor_down", show=False), Binding("k", "cursor_up", show=False)]
_HL = [Binding("h", "scroll_left", show=False), Binding("l", "scroll_right", show=False)]


class VimDataTable(DataTable):
    BINDINGS = _JK + _HL


class VimOptionList(OptionList):
    BINDINGS = _JK


class VimTree(Tree):
    BINDINGS = _JK + _HL


class VimTextArea(TextArea):
    """Read-only viewer: j/k move the cursor, h/l pan."""

    BINDINGS = _JK + _HL


# -- app ----------------------------------------------------------------------


class AwsNav(App):
    TITLE = "awsnav"
    CSS = """
    #filter { dock: top; display: none; }
    #filter.visible { display: block; }
    DataTable { height: 1fr; }
    #note { height: auto; padding: 0 1; color: $warning; display: none; }
    #note.visible { display: block; }
    TextArea { height: 1fr; border: none; }
    """
    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("colon", "jump", "Jump to ID/ARN", key_display=":"),
    ]

    def __init__(self, engine: Engine, context: str) -> None:
        super().__init__()
        self.engine = engine
        self.context = context

    def on_mount(self) -> None:
        self.push_screen(HomeScreen())

    async def call(self, fn: Callable, *args, **kwargs) -> Any:
        """Run a blocking engine call off the UI thread; report errors."""
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except Exception as e:  # noqa: BLE001 - surface every AWS/SDK error in the UI
            self.notify(str(e), title=type(e).__name__, severity="error", timeout=10)
            return None

    # navigation -------------------------------------------------------------

    def open_list(self, target: Target, crumbs: list[str]) -> None:
        self.push_screen(screen_for(ListScreen, target.rtype)(target, crumbs))

    def open_detail(self, rtype: ResourceType, item: dict, crumbs: list[str], ctx: dict) -> None:
        self.push_screen(screen_for(DetailScreen, rtype)(rtype, item, crumbs, ctx))

    def activate(self, rtype: ResourceType, item: dict, crumbs: list[str], ctx: dict) -> None:
        """What Enter does: open the type's `enter` relation/document/panel if
        it applies to this item (open a bucket, a folder, a log), else detail."""
        name = rtype.enter
        if name:
            item_id, label = rtype.item_id(item), rtype.item_label(item)
            for rel in rtype.relations:
                if rel.name == name and rel.available(item, item_id, ctx):
                    return self.follow(rtype, rel, item, crumbs, ctx)
            for doc in rtype.documents:
                if doc.name == name and doc.available(item, item_id, ctx):
                    return self.push_screen(DocumentScreen(crumbs + [label, name], rtype, doc, item, ctx))
            for panel in rtype.panels:
                if panel.name == name and panel.available(item, item_id, ctx):
                    return self.push_screen(PanelScreen(crumbs + [label, name], rtype, panel, item, ctx))
        self.open_detail(rtype, item, crumbs, ctx)

    def follow(self, rtype: ResourceType, rel: Relation, item: dict, crumbs: list[str], ctx: dict) -> None:
        label = rtype.item_label(item)
        tail = [label] if rel.crumb == "item" else [label, rel.name]
        self.open_list(self.engine.follow(rel, item, ctx), crumbs + tail)

    async def open_lookup(self, value: str, crumbs: list[str]) -> None:
        value = value.strip()
        target = self.engine.lookup(value)
        if target is None:
            self.notify(f"Don't know what {value!r} is", severity="warning")
            return
        items = await self.call(self.engine.fetch, target)
        if items is None:
            return
        crumbs = crumbs + [target.rtype.title]
        if not items:
            self.notify(f"{value} not found", severity="warning")
        elif len(items) == 1 and _names(value, target.rtype.item_id(items[0])):
            self.activate(target.rtype, items[0], crumbs, target.params)
        else:
            self.open_list(target, crumbs)

    def action_jump(self) -> None:
        async def done(value: str | None) -> None:
            if value:
                await self.open_lookup(value, ["Jump"])

        self.push_screen(JumpScreen(), done)


def _names(value: str, item_id: Any) -> bool:
    """Does the looked-up value name this item exactly (as opposed to a
    prefix/folder that happens to contain one item)?"""
    return value.rstrip("/").endswith(str(item_id).rstrip("/"))


# -- screens ------------------------------------------------------------------


class Base(Screen):
    BINDINGS = [Binding("escape", "back", "Back")]

    def __init__(self, crumbs: list[str]) -> None:
        super().__init__()
        self.crumbs = crumbs

    @property
    def nav(self) -> AwsNav:
        return self.app  # type: ignore[return-value]

    def header(self) -> Crumbs:
        return Crumbs(self.crumbs, self.nav.context)

    def action_back(self) -> None:
        if len(self.app.screen_stack) > 2:
            self.app.pop_screen()


class HomeScreen(Base):
    def __init__(self) -> None:
        super().__init__(["Services"])

    def compose(self) -> ComposeResult:
        yield self.header()
        options: list[Option | None] = []
        for svc, types in self.nav.engine.roots():
            if options:
                options.append(None)
            options.append(Option(Text(svc, style="bold"), disabled=True))
            options.extend(Option(f"  {rt.title}", id=rt.qname) for rt in types)
        yield VimOptionList(*options)
        yield Footer()

    @on(OptionList.OptionSelected)
    def chosen(self, event: OptionList.OptionSelected) -> None:
        rt = self.nav.engine.registry.get(event.option.id)
        svc = self.nav.engine.registry.services[rt.service].title
        self.nav.open_list(Target(rt), [svc, rt.title])


class ItemScreen(Base):
    """A screen showing one or more items of a resource type. Relations,
    documents, panels and tags act on `current()`, with `ctx`."""

    rtype: ResourceType
    ctx: dict

    def current(self) -> dict | None:
        raise NotImplementedError

    def item_crumbs(self, item: dict) -> list[str]:
        return self.crumbs + [self.rtype.item_label(item)]

    def _facet(self, action: str, name: str | None):
        if action == "relation":
            return self.rtype.relation(name)
        if action == "document":
            return next(d for d in self.rtype.documents if d.name == name)
        if action == "panel":
            return next(p for p in self.rtype.panels if p.name == name)
        return self.rtype.tags

    def _available(self, facet, item: dict | None) -> bool:
        return item is not None and facet is not None and facet.available(item, self.rtype.item_id(item), self.ctx)

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        # Grey out anything that doesn't apply to the highlighted item.
        if action in ("relation", "document", "panel", "tags"):
            facet = self._facet(action, parameters[0] if parameters else None)
            return True if self._available(facet, self.current()) else None
        if action in ("related", "detail"):
            return True if self.current() is not None else None
        return True

    def _ready(self, action: str, name: str | None = None):
        item = self.current()
        facet = self._facet(action, name)
        if not self._available(facet, item):
            self.notify(f"Not available for this item", severity="warning")
            return None, None
        return item, facet

    def action_relation(self, name: str) -> None:
        item, rel = self._ready("relation", name)
        if item is not None:
            self.nav.follow(self.rtype, rel, item, self.crumbs_for_follow(), self.ctx)

    def crumbs_for_follow(self) -> list[str]:
        return self.crumbs

    def action_document(self, name: str) -> None:
        item, doc = self._ready("document", name)
        if item is not None:
            self.app.push_screen(DocumentScreen(self.item_crumbs(item) + [name], self.rtype, doc, item, self.ctx))

    def action_panel(self, name: str) -> None:
        item, panel = self._ready("panel", name)
        if item is not None:
            self.app.push_screen(PanelScreen(self.item_crumbs(item) + [name], self.rtype, panel, item, self.ctx))

    def action_tags(self) -> None:
        item, _ = self._ready("tags")
        if item is not None:
            self.app.push_screen(TagsScreen(self.item_crumbs(item) + ["Tags"], self.rtype, item, self.ctx))

    def action_related(self) -> None:
        item = self.current()
        if item is None:
            return
        rt = self.rtype
        entries = [(f"relation:{r.name}", r.name, r.key) for r in rt.relations if self._available(r, item)]
        entries += [(f"panel:{p.name}", p.name, p.key) for p in rt.panels if self._available(p, item)]
        entries += [(f"document:{d.name}", d.name, d.key) for d in rt.documents if self._available(d, item)]
        if self._available(rt.tags, item):
            entries.append(("tags:", "Tags", "t"))

        def done(choice: str | None) -> None:
            if choice:
                kind, _, name = choice.partition(":")
                getattr(self, f"action_{kind}")(*([name] if name else []))

        self.app.push_screen(RelatedPicker(entries), done)


class ListScreen(ItemScreen):
    BINDINGS = [
        Binding("slash", "filter", "Filter", key_display="/"),
        Binding("r", "refresh", "Refresh"),
        Binding("g", "related", "Related"),
    ]

    def __init__(self, target: Target, crumbs: list[str]) -> None:
        super().__init__(crumbs)
        self.target = target
        self.rtype = target.rtype
        self.ctx = target.params
        self.items: list[dict] = []

    def compose(self) -> ComposeResult:
        yield self.header()
        yield Input(placeholder="filter…", id="filter", disabled=True)
        table = VimDataTable(cursor_type="row", zebra_stripes=True)
        table.add_columns(*self.rtype.columns)
        yield table
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(DataTable).focus()
        self.run_worker(self.load(), exclusive=True)

    async def load(self, refresh: bool = False) -> None:
        table = self.query_one(DataTable)
        table.loading = True
        items = await self.nav.call(self.nav.engine.fetch, self.target, refresh=refresh)
        table.loading = False
        if items is not None:
            self.items = items
            self.populate()
            if not items:
                self.notify(f"No {self.rtype.title.lower()}", timeout=3)

    def populate(self) -> None:
        table = self.query_one(DataTable)
        needle = self.query_one("#filter", Input).value.lower()
        table.clear()
        for i, item in enumerate(self.items):
            row = self.rtype.row(item)
            if needle and not any(needle in c.lower() for c in row):
                continue
            table.add_row(*row, key=str(i))
        self.refresh_bindings()

    def current(self) -> dict | None:
        table = self.query_one(DataTable)
        if table.row_count == 0:
            return None
        key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        return self.items[int(key)]

    @on(DataTable.RowHighlighted)
    def highlighted(self) -> None:
        self.refresh_bindings()

    @on(DataTable.RowSelected)
    def selected(self) -> None:
        if (item := self.current()) is not None:
            self.nav.activate(self.rtype, item, self.crumbs, self.ctx)

    def action_detail(self) -> None:
        if (item := self.current()) is not None:
            self.nav.open_detail(self.rtype, item, self.crumbs, self.ctx)

    def action_refresh(self) -> None:
        self.run_worker(self.load(refresh=True), exclusive=True)

    def action_filter(self) -> None:
        box = self.query_one("#filter", Input)
        box.disabled = False
        box.add_class("visible")
        box.focus()

    @on(Input.Changed, "#filter")
    def filtered(self) -> None:
        self.populate()

    @on(Input.Submitted, "#filter")
    def filter_done(self) -> None:
        self.query_one(DataTable).focus()

    def action_back(self) -> None:
        box = self.query_one("#filter", Input)
        if box.has_focus or box.value:
            box.value = ""
            box.remove_class("visible")
            box.disabled = True
            self.query_one(DataTable).focus()
            return
        super().action_back()


class DetailScreen(ItemScreen):
    """The raw item as a tree. Any value that looks like a known ID/ARN is a
    link: select it to jump there, even without a declared relation."""

    BINDINGS = [
        Binding("g", "related", "Related"),
        Binding("y", "raw", "JSON"),
    ]

    def __init__(self, rtype: ResourceType, item: dict, crumbs: list[str], ctx: dict) -> None:
        super().__init__(crumbs + [rtype.item_label(item)])
        self.rtype = rtype
        self.item = item
        self.ctx = ctx

    def current(self) -> dict | None:
        return self.item

    def item_crumbs(self, item: dict) -> list[str]:
        return self.crumbs  # already ends with this item's label

    def crumbs_for_follow(self) -> list[str]:
        return self.crumbs[:-1]  # follow() appends the item label itself

    def compose(self) -> ComposeResult:
        yield self.header()
        tree: Tree[str] = VimTree(Text(self.rtype.item_label(self.item), style="bold"))
        tree.show_root = False
        self._build(tree.root, self.item, depth=0)
        tree.root.expand()
        yield tree
        yield Footer()

    def _build(self, node: TreeNode, value: Any, depth: int) -> None:
        children = value.items() if isinstance(value, dict) else enumerate(value)
        for k, v in children:
            key = f"[{k}]" if isinstance(k, int) else str(k)
            if isinstance(v, (dict, list)) and v:
                size = f" ({len(v)})" if isinstance(v, list) else ""
                child = node.add(Text.assemble((key, "bold"), (size, "dim")), expand=depth < 2)
                self._build(child, v, depth + 1)
                continue
            text = expr.fmt(v)
            linked = isinstance(v, str) and self.nav.engine.registry.lookup(v) is not None
            style = "underline cyan" if linked else ""
            node.add_leaf(Text.assemble((f"{key}: ", "bold"), (text, style)), data=v if linked else None)

    @on(Tree.NodeSelected)
    async def follow_link(self, event: Tree.NodeSelected) -> None:
        if event.node.data:
            await self.nav.open_lookup(event.node.data, self.crumbs)

    def action_raw(self) -> None:
        raw = Document("JSON", None, None, "@", format="json")
        self.app.push_screen(DocumentScreen(self.crumbs + ["JSON"], self.rtype, raw, self.item, self.ctx))


class DocumentScreen(Base):
    """Read-only text with syntax highlighting (virtualized, so a 1 MiB
    object is fine). Binary content is shown as a hex dump."""

    def __init__(self, crumbs: list[str], rtype: ResourceType, doc: Document, item: dict, ctx: dict) -> None:
        super().__init__(crumbs)
        self.rtype, self.doc, self.item, self.ctx = rtype, doc, item, ctx
        self.result: DocText | None = None

    @property
    def text(self) -> str | None:
        return self.result.text if self.result else None

    def compose(self) -> ComposeResult:
        yield self.header()
        yield Static(id="note")
        yield VimTextArea(read_only=True, show_line_numbers=True, soft_wrap=False)
        yield Footer()

    async def on_mount(self) -> None:
        area = self.query_one(TextArea)
        area.loading = True
        result = await self.nav.call(self.nav.engine.document, self.rtype, self.doc, self.item, self.ctx)
        area.loading = False
        if result is None:
            return
        self.result = result
        notes = [n for n in (result.note, "binary content, shown as hex" if result.binary else None,
                             "(empty)" if not result.text else None) if n]
        note = self.query_one("#note", Static)
        note.update(" · ".join(notes))
        note.set_class(bool(notes), "visible")
        area.language = None if result.binary else _language(self.doc, result, area)
        area.load_text(result.text)
        area.focus()


def _language(doc: Document, result: DocText, area: TextArea) -> str | None:
    if doc.format == "json":
        name = "json"
    elif result.filename:
        name = Syntax.guess_lexer(result.filename, result.text[:4096])
    elif result.text.startswith("#!"):
        name = "bash"
    else:
        return None
    name = {"js": "javascript", "md": "markdown", "sh": "bash", "yml": "yaml"}.get(name, name)
    return name if name in area.available_languages else None


class PanelScreen(Base):
    """A key/value view assembled from several calls (spec `panels`)."""

    def __init__(self, crumbs: list[str], rtype: ResourceType, panel: Panel, item: dict, ctx: dict) -> None:
        super().__init__(crumbs)
        self.rtype, self.panel, self.item, self.ctx = rtype, panel, item, ctx
        self.values: dict[str, str] | None = None

    def compose(self) -> ComposeResult:
        yield self.header()
        table = VimDataTable(cursor_type="row", zebra_stripes=True)
        table.add_columns("Property", "Value")
        yield table
        yield Footer()

    async def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.loading = True
        rows = await self.nav.call(self.nav.engine.panel, self.rtype, self.panel, self.item, self.ctx)
        table.loading = False
        self.values = {}
        for v in rows or []:
            table.add_row(Text(v.label, style="bold"), Text(v.value, style="red" if v.error else ""))
            self.values[v.label] = v.value


class TagsScreen(Base):
    def __init__(self, crumbs: list[str], rtype: ResourceType, item: dict, ctx: dict) -> None:
        super().__init__(crumbs)
        self.rtype, self.item, self.ctx = rtype, item, ctx

    def compose(self) -> ComposeResult:
        yield self.header()
        table = VimDataTable(cursor_type="row", zebra_stripes=True)
        table.add_columns("Key", "Value")
        yield table
        yield Footer()

    async def on_mount(self) -> None:
        tags = await self.nav.call(self.nav.engine.tags, self.rtype, self.item, self.ctx)
        table = self.query_one(DataTable)
        for k, v in tags or []:
            table.add_row(k, v)
        if tags == []:
            self.notify("No tags", timeout=3)


# -- modals -------------------------------------------------------------------


class RelatedPicker(ModalScreen[str]):
    DEFAULT_CSS = """
    RelatedPicker { align: center middle; }
    RelatedPicker OptionList { width: 50; height: auto; max-height: 80%; border: round $accent; }
    """
    BINDINGS = [Binding("escape", "dismiss", "Close")]

    def __init__(self, entries: list[tuple[str, str, str | None]]) -> None:
        super().__init__()
        self.entries = entries

    def compose(self) -> ComposeResult:
        options = [
            Option(Text.assemble((f"{key or ' '}  ", "bold cyan"), name), id=oid) for oid, name, key in self.entries
        ]
        picker = VimOptionList(*options)
        picker.border_title = "Go to"
        yield picker

    @on(OptionList.OptionSelected)
    def chosen(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)


class JumpScreen(ModalScreen[str]):
    DEFAULT_CSS = """
    JumpScreen { align: center middle; }
    JumpScreen Input { width: 80; border: round $accent; }
    """
    BINDINGS = [Binding("escape", "dismiss", "Close")]

    def compose(self) -> ComposeResult:
        box = Input(placeholder="vpc-…, sg-…, i-…, s3://bucket/key, arn:aws:…")
        box.border_title = "Jump to ID / ARN / S3 URI"
        yield box

    @on(Input.Submitted)
    def submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)


# -- per-type bindings ----------------------------------------------------------

_screen_classes: dict[tuple[type, str], type] = {}


def screen_for(base: type[ItemScreen], rtype: ResourceType) -> type[ItemScreen]:
    """A subclass of `base` whose BINDINGS include the type's relation,
    document, panel and tag keys, so the footer documents exactly what's
    reachable (and greys out what isn't, via check_action)."""
    cache_key = (base, rtype.qname)
    if cache_key not in _screen_classes:
        bindings = []
        if base is ListScreen and rtype.enter:
            # Enter follows a relation for this type, so detail needs its own key.
            bindings.append(Binding("d", "detail", "Detail"))
        bindings += [Binding(r.key, f"relation({r.name!r})", r.name) for r in rtype.relations if r.key]
        bindings += [Binding(p.key, f"panel({p.name!r})", p.name) for p in rtype.panels if p.key]
        bindings += [Binding(d.key, f"document({d.name!r})", d.name) for d in rtype.documents if d.key]
        if rtype.tags:
            bindings.append(Binding("t", "tags", "Tags"))
        name = f"{base.__name__}_{rtype.service}_{rtype.name}"
        _screen_classes[cache_key] = type(name, (base,), {"BINDINGS": bindings})
    return _screen_classes[cache_key]
