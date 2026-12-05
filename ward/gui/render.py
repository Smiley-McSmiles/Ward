"""Render trees into native GTK widgets - never a web view.

Text runs become escaped Pango markup in wrapping, selectable labels; code blocks become read-only GtkSourceView
views (or monospace labels without GtkSourceView); tables become a grid in a horizontal scroller; quotes and
spoilers are boxes styled in style.css.  Parsed trees are cached per message, and long messages are parsed in the
worker pool by the caller."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
import csv
import io
import re

from gi.repository import GLib, Gtk, Pango

from .. import deps
from ..core.markup import parse as parse_markup
from ..core.markup.latex import (
    MathBigOp,
    MathFrac,
    MathMatrix,
    MathNode,
    MathSeq,
    MathSqrt,
    MathSubSup,
    _node_pango,
    latex_to_pango,
    parse_latex,
)
from ..core.markup.tree import (
    BOLD,
    CODE,
    DIRECTIVE,
    ITALIC,
    LINK,
    MATH,
    MENTION,
    SPOILER,
    STRIKE,
    CodeBlock,
    Document,
    Heading,
    Inlines,
    ListBlock,
    MathBlock,
    Paragraph,
    Quote,
    Rule,
    Run,
    Table,
)
from ..i18n import _

_cache: OrderedDict[tuple, tuple[Document, int]] = OrderedDict()
_cache_chars = 0
_MAX_CACHE_ENTRIES = 2000
_MAX_CACHE_CHARS = 2_000_000
_MAX_HIGHLIGHT_CHARS = 50_000
HEADING_SIZES = {1: "x-large", 2: "large", 3: "large"}


def parsed(key, text: str, is_markdown: bool, nicknames=None, others_markdown: bool = False) -> Document:
    global _cache_chars
    nicks_key = frozenset(nicknames) if (nicknames and "@" in text) else None
    k = (key, len(text), hash(text), is_markdown, others_markdown, nicks_key)
    entry = _cache.get(k)
    if entry is None:
        doc = parse_markup(text, is_markdown, nicknames, others_markdown)
        cost = len(text)
        _cache[k] = (doc, cost)
        _cache_chars += cost
        while len(_cache) > _MAX_CACHE_ENTRIES or (_cache_chars > _MAX_CACHE_CHARS and len(_cache) > 1):
            _old_k, (_old_doc, old_cost) = _cache.popitem(last=False)
            _cache_chars -= old_cost
    else:
        doc = entry[0]
        _cache.move_to_end(k)
    return doc


_TASK_LINE_RE = re.compile(r"^((?:\s*>\s*)*\s*(?:[-*+]|\d+[.)])\s+\[)([ xX])(\](?:\s|$).*)")
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")


def toggle_task_in_markdown(body: str, task_index: int) -> str | None:
    """Flip the task_index-th Markdown task checkbox ('[ ]' <-> '[x]'), skipping fenced code blocks."""
    if task_index < 0 or not body:
        return None
    lines = body.splitlines(keepends=True)
    in_fence = False
    seen = 0
    for i, line in enumerate(lines):
        stripped = line.rstrip("\r\n")
        if _FENCE_RE.match(stripped):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = _TASK_LINE_RE.match(stripped)
        if m:
            if seen == task_index:
                ending = line[len(stripped):]
                new_mark = " " if m.group(2).lower() == "x" else "x"
                lines[i] = m.group(1) + new_mark + m.group(3) + ending
                return "".join(lines)
            seen += 1
    return None


def table_to_csv(t: Table) -> str:
    """Serialize a Markdown Table into RFC 4180 CSV text."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    if t.header:
        writer.writerow(["".join(r.text for r in cell) for cell in t.header])
    for row in t.rows:
        writer.writerow(["".join(r.text for r in cell) for cell in row])
    return buf.getvalue().rstrip("\n")


_CODE_EXTENSIONS: dict[str, str] = {
    "python": "py", "py": "py", "python3": "py",
    "bash": "sh", "sh": "sh", "shell": "sh", "zsh": "sh", "fish": "sh",
    "javascript": "js", "js": "js", "mjs": "js", "cjs": "js",
    "typescript": "ts", "ts": "ts", "mts": "ts",
    "tsx": "tsx", "jsx": "jsx",
    "kotlin": "kt", "kt": "kt", "kts": "kts",
    "java": "java",
    "c": "c", "h": "h",
    "cpp": "cpp", "c++": "cpp", "cc": "cpp", "cxx": "cpp", "hpp": "hpp",
    "csharp": "cs", "cs": "cs", "c#": "cs",
    "go": "go", "golang": "go",
    "rust": "rs", "rs": "rs",
    "ruby": "rb", "rb": "rb",
    "php": "php",
    "swift": "swift",
    "dart": "dart",
    "scala": "scala",
    "lua": "lua",
    "perl": "pl", "pl": "pl",
    "r": "r",
    "sql": "sql",
    "html": "html", "htm": "html",
    "css": "css", "scss": "scss", "sass": "sass",
    "xml": "xml", "svg": "svg",
    "json": "json", "jsonc": "json",
    "yaml": "yaml", "yml": "yaml",
    "toml": "toml",
    "ini": "ini", "conf": "conf", "cfg": "cfg",
    "markdown": "md", "md": "md",
    "diff": "diff", "patch": "patch",
    "powershell": "ps1", "ps1": "ps1", "pwsh": "ps1",
    "bat": "bat", "batch": "bat", "cmd": "bat",
    "zig": "zig",
    "nix": "nix",
    "haskell": "hs", "hs": "hs",
    "elixir": "ex", "ex": "ex", "exs": "exs",
    "clojure": "clj", "clj": "clj",
    "proto": "proto", "protobuf": "proto",
    "graphql": "graphql", "gql": "graphql",
    "csv": "csv",
    "txt": "txt", "text": "txt", "plaintext": "txt",
}


def code_filename(language: str) -> str:
    """Suggested default filename for saving a fenced code block."""
    token = (language or "").strip().lower().split()[0] if (language or "").strip() else ""
    token = token.split("{", 1)[0].strip()
    if token in ("dockerfile", "docker"):
        return "Dockerfile"
    if token in ("makefile", "make"):
        return "Makefile"
    ext = _CODE_EXTENSIONS.get(token, "txt")
    return f"snippet.{ext}"


def _save_text_dialog(parent: Gtk.Widget, text: str, filename: str, button: Gtk.Button | None = None) -> None:
    dialog = Gtk.FileDialog(initial_name=filename)

    def done(d, res):
        try:
            f = d.save_finish(res)
        except GLib.Error:
            return
        if f is not None and f.get_path():
            try:
                with open(f.get_path(), "w", encoding="utf-8") as fh:
                    fh.write(text)
                if button is not None:
                    button.set_icon_name("ward-check-symbolic")
            except OSError as e:
                from . import compat
                compat.toast(parent, str(e))

    root = parent.get_root()
    dialog.save(root if isinstance(root, Gtk.Window) else None, None, done)


def _run_plain_len(r: Run) -> int:
    if MATH in r.styles:
        try:
            ok, _attrs, plain, _accel = Pango.parse_markup(latex_to_pango(r.text), -1, "\0")
            if ok:
                return len(plain)
        except GLib.Error:
            pass
    return len(r.text)


def inline_code_ranges(runs: Inlines) -> list[tuple[int, int, str]]:
    """Character ranges of inline-code runs in the label's plain text, with their contents."""
    ranges = []
    start = 0
    for r in runs:
        end = start + _run_plain_len(r)
        if CODE in r.styles and r.text:
            ranges.append((start, end, r.text))
        start = end
    return ranges


def markup(runs: Inlines, revealed: set[int] | None = None, dark: bool = False) -> str:
    out = []
    for r in runs:
        st = r.styles
        if MATH in st:
            t = latex_to_pango(r.text)
        else:
            t = GLib.markup_escape_text(r.text)
        if CODE in st:
            t = "<tt><span bgalpha='12%%' background='%s'>%s</span></tt>" % ("#ffffff" if dark else "#000000", t)
        if BOLD in st:
            t = "<b>%s</b>" % t
        if ITALIC in st:
            t = "<i>%s</i>" % t
        if STRIKE in st:
            t = "<s>%s</s>" % t
        if DIRECTIVE in st:
            t = "<span alpha='45%%'>%s</span>" % t
        if MENTION in st:
            t = "<b><span foreground='%s'>%s</span></b>" % ("#99c1f1" if dark else "#1c71d8", t)
        if SPOILER in st and not (revealed and r.spoiler_id in revealed):
            col = "#77767b"
            t = "<span background='%s' foreground='%s' fgalpha='1'>%s</span>" % (col, col, t)
        if LINK in st and r.href:
            t = "<a href=\"%s\">%s</a>" % (GLib.markup_escape_text(r.href), t)
        out.append(t)
    return "".join(out)


class Renderer:
    """Builds the widgets of one message.  on_link(uri, text) decides what clicking a link does."""

    def __init__(self, on_link: Callable[[str, str], bool] | None = None, dark: bool = False,
                 large_emoji: bool = False, action: bool = False,
                 on_code_copy: Callable[[str], None] | None = None,
                 on_task_toggle: Callable[[int], None] | None = None):
        self.on_link = on_link
        self.dark = dark
        self.large_emoji = large_emoji
        self.action = action
        self.on_code_copy = on_code_copy
        self.on_task_toggle = on_task_toggle
        self._task_counter = 0

    def build(self, doc: Document) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._append_blocks(box, doc.blocks)
        return box

    @staticmethod
    def _is_inline_block(b) -> bool:
        if isinstance(b, (Paragraph, Heading)):
            return True
        if isinstance(b, Quote):
            return all(Renderer._is_inline_block(c) for c in b.children)
        if isinstance(b, ListBlock):
            return all(all(Renderer._is_inline_block(c) for c in item.children) for item in b.items)
        return False

    def _append_blocks(self, box: Gtk.Box, blocks) -> None:
        pending: list = []

        def flush() -> None:
            if not pending:
                return
            if len(pending) == 1 and isinstance(pending[0], (Paragraph, Heading, Quote)):
                w = self.block(pending[0])
            else:
                w = self._merged_text(pending)
            if w is not None:
                box.append(w)
            pending.clear()

        for b in blocks:
            if self._is_inline_block(b):
                pending.append(b)
            else:
                flush()
                w = self.block(b)
                if w is not None:
                    box.append(w)
        flush()

    def _merged_text(self, blocks) -> Gtk.Label:
        all_runs: list[Run] = []
        task_ranges: list[tuple[int, int, int]] = []
        char_pos = [0]
        rule_line = "────────────────────────"
        quote_col = "#99c1f1" if self.dark else "#1c71d8"

        def push_run(r: Run) -> None:
            all_runs.append(r)
            char_pos[0] += _run_plain_len(r)

        def push_runs(runs: Inlines) -> None:
            for r in runs:
                push_run(r)

        def _list_prefix(lb: ListBlock, i: int, item, depth: int) -> str:
            indent = "  " * depth
            if item.checked is not None:
                return "%s%s " % (indent, "☑" if item.checked else "☐")
            return ("%s%d. " % (indent, lb.start + i)) if lb.ordered else ("%s• " % indent)

        def collect_runs(blks, depth: int = 0, qdepth: int = 0) -> None:
            qpre = "┃ " * qdepth
            for idx, b in enumerate(blks):
                if idx > 0:
                    push_run(Run("\n" if depth > 0 else "\n\n"))
                if isinstance(b, Paragraph):
                    if qpre:
                        push_run(Run(qpre))
                    push_runs(b.inlines)
                elif isinstance(b, Heading):
                    if qpre:
                        push_run(Run(qpre))
                    push_runs(b.inlines)
                elif isinstance(b, Rule):
                    if qpre:
                        push_run(Run(qpre))
                    push_run(Run(rule_line))
                elif isinstance(b, Quote):
                    collect_runs(b.children, depth, qdepth + 1)
                elif isinstance(b, ListBlock):
                    for i, item in enumerate(b.items):
                        if i > 0:
                            push_run(Run("\n"))
                        if qpre:
                            push_run(Run(qpre))
                        prefix = _list_prefix(b, i, item, depth)
                        if item.checked is not None:
                            t_idx = self._task_counter
                            self._task_counter += 1
                            glyph_start = char_pos[0] + len("  " * depth)
                            task_ranges.append((glyph_start, glyph_start + 2, t_idx))
                        push_run(Run(prefix))
                        collect_runs(item.children, depth + 1, qdepth)

        def build_markup(blks, revealed: set[int] | None, depth: int = 0, qdepth: int = 0) -> str:
            parts: list[str] = []
            qbar = ("<span foreground='%s'>%s</span>" % (quote_col, "┃ " * qdepth)) if qdepth else ""
            for idx, b in enumerate(blks):
                if idx > 0:
                    parts.append("\n" if depth > 0 else "\n\n")
                if isinstance(b, Paragraph):
                    parts.append(qbar + markup(b.inlines, revealed, self.dark))
                elif isinstance(b, Heading):
                    size = HEADING_SIZES.get(b.level, "medium")
                    parts.append("%s<span size='%s' weight='bold'>%s</span>" % (
                        qbar, size, markup(b.inlines, revealed, self.dark)))
                elif isinstance(b, Rule):
                    parts.append("%s<span foreground='#77767b'>%s</span>" % (qbar, rule_line))
                elif isinstance(b, Quote):
                    parts.append(build_markup(b.children, revealed, depth, qdepth + 1))
                elif isinstance(b, ListBlock):
                    for i, item in enumerate(b.items):
                        if i > 0:
                            parts.append("\n")
                        prefix = GLib.markup_escape_text(_list_prefix(b, i, item, depth))
                        parts.append(qbar + prefix + build_markup(item.children, revealed, depth + 1, qdepth))
            return "".join(parts)

        collect_runs(blocks)
        return self.text(all_runs, markup_fn=lambda rev: build_markup(blocks, rev), task_ranges=task_ranges)

    # ------------------------------------------------------------------ blocks
    def block(self, b) -> Gtk.Widget | None:
        if isinstance(b, Paragraph):
            return self.text(b.inlines)
        if isinstance(b, Heading):
            size = HEADING_SIZES.get(b.level, "medium")
            return self.text(b.inlines, "<span size='%s' weight='bold'>%s</span>" % (
                size, markup(b.inlines, dark=self.dark)))
        if isinstance(b, CodeBlock):
            return self.code(b.text, b.language)
        if isinstance(b, MathBlock):
            return self.math(b.text)
        if isinstance(b, Quote):
            q = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, css_classes=["quote-block"])
            self._append_blocks(q, b.children)
            return q
        if isinstance(b, ListBlock):
            # boxes, not a Gtk.Grid: a grid measures its height at its narrowest, so wrapping text inside it
            # made bubbles far too tall
            items = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            for i, item in enumerate(b.items):
                line = Gtk.Box(spacing=6)
                if item.checked is not None:
                    bullet: Gtk.Widget = Gtk.CheckButton(active=bool(item.checked), sensitive=False,
                                                         valign=Gtk.Align.START)
                else:
                    bullet = Gtk.Label(label=("%d." % (b.start + i)) if b.ordered else "•", xalign=1,
                                       css_classes=["message-text"], valign=Gtk.Align.START)
                line.append(bullet)
                inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
                for c in item.children:
                    w = self.block(c)
                    if w is not None:
                        inner.append(w)
                line.append(inner)
                items.append(line)
            return items
        if isinstance(b, Table):
            return self.table(b)
        if isinstance(b, Rule):
            return Gtk.Separator(margin_top=4, margin_bottom=4)
        return None

    def text(self, runs: Inlines, markup_override: str | None = None,
             markup_fn: Callable[[set[int]], str] | None = None,
             task_ranges: list[tuple[int, int, int]] | None = None) -> Gtk.Label:
        lbl = Gtk.Label(xalign=0, wrap=True, selectable=True, css_classes=["message-text"], hexpand=True,
                        max_width_chars=90)
        lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        # focusable, or a selection could not be copied with Ctrl+C
        if self.action:
            lbl.add_css_class("action")
        if markup_override is None and markup_fn is None and not runs:
            return lbl
        if markup_override is None and markup_fn is None and len(runs) == 1 and not runs[0].styles and not runs[0].href:
            lbl.set_text(runs[0].text)
            return lbl
        has_link = False
        has_code = False
        has_spoiler = False
        for r in runs:
            st = r.styles
            if LINK in st and r.href:
                has_link = True
            if CODE in st:
                has_code = True
            if SPOILER in st:
                has_spoiler = True
        revealed: set[int] = set()
        if markup_fn is not None:
            lbl.set_markup(markup_fn(revealed))
        else:
            lbl.set_markup(markup_override if markup_override is not None else markup(runs, revealed, self.dark))
        if has_link:
            lbl.connect("activate-link", self._link, runs)
        if self.on_code_copy is not None and has_code:
            self._attach_inline_code(lbl, runs)
        if self.on_task_toggle is not None and task_ranges:
            self._attach_task_toggle(lbl, task_ranges)
        if has_spoiler:
            click = Gtk.GestureClick()

            def reveal(*_a):
                revealed.update(r.spoiler_id for r in runs if SPOILER in r.styles)
                lbl.set_markup(markup_fn(revealed) if markup_fn is not None else markup(runs, revealed, self.dark))
            click.connect("released", reveal)
            lbl.add_controller(click)
            lbl.set_tooltip_text(_("Spoiler: click to reveal"))
        return lbl

    def _attach_inline_code(self, lbl: Gtk.Label, runs: Inlines) -> None:
        ranges = inline_code_ranges(runs)
        if not ranges:
            return
        state = {"code": None}
        click = Gtk.GestureClick(button=1)
        click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        click.connect("pressed", self._code_pressed, lbl, ranges, state)
        click.connect("released", self._code_clicked, lbl, ranges, state)
        lbl.add_controller(click)

    def _attach_task_toggle(self, lbl: Gtk.Label, ranges: list[tuple[int, int, int]]) -> None:
        state: dict[str, int | None] = {"idx": None}
        click = Gtk.GestureClick(button=1)
        click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        click.connect("pressed", self._task_pressed, lbl, ranges, state)
        click.connect("released", self._task_clicked, ranges, state)
        lbl.add_controller(click)

    def _task_at(self, label: Gtk.Label, ranges: list[tuple[int, int, int]], x: float, y: float) -> int | None:
        layout = label.get_layout()
        if layout is None:
            return None
        ox, oy = label.get_layout_offsets()
        found, index, _trailing = layout.xy_to_index(int((x - ox) * Pango.SCALE),
                                                     int((y - oy) * Pango.SCALE))
        if not found:
            return None
        text = label.get_text()
        char_index = len(text.encode("utf-8")[:max(0, index)].decode("utf-8", "ignore"))
        for start, end, task_idx in ranges:
            if start <= char_index < end:
                return task_idx
        return None

    def _task_pressed(self, gesture, n_press, x, y, label, ranges, state) -> None:
        state["idx"] = None
        if n_press != 1:
            return
        idx = self._task_at(label, ranges, x, y)
        if idx is not None:
            state["idx"] = idx
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)

    def _task_clicked(self, _gesture, n_press, _x, _y, _ranges, state) -> None:
        idx = state["idx"]
        state["idx"] = None
        if n_press == 1 and idx is not None and self.on_task_toggle is not None:
            self.on_task_toggle(idx)

    def _code_at(self, label, ranges, x, y) -> str | None:
        layout = label.get_layout()
        if layout is None:
            return None
        ox, oy = label.get_layout_offsets()
        # Gesture coordinates and the label offsets are pixels; Pango's hit test wants Pango units.
        found, index, _trailing = layout.xy_to_index(int((x - ox) * Pango.SCALE),
                                                     int((y - oy) * Pango.SCALE))
        if not found:
            return None
        text = label.get_text()
        # Pango indexes are byte offsets into the UTF-8 text; the runs and ranges are in characters.
        char_index = len(text.encode("utf-8")[:max(0, index)].decode("utf-8", "ignore"))
        for start, end, code in ranges:
            if start <= char_index < end:
                return code
        return None

    def _code_pressed(self, gesture, n_press, x, y, label, ranges, state) -> None:
        state["code"] = None
        if n_press != 1:
            return
        code = self._code_at(label, ranges, x, y)
        if code is not None:
            state["code"] = code
            # Claim this click so the selectable label does not turn it into a text cursor move.
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)

    def _code_clicked(self, _gesture, n_press, _x, _y, label, _ranges, state) -> None:
        code = state["code"]
        state["code"] = None
        if n_press != 1 or code is None:
            return
        label.get_clipboard().set(code)
        if self.on_code_copy is not None:
            self.on_code_copy(code)

    def _link(self, label, uri, runs) -> bool:
        if self.on_link is None:
            return False
        text = "".join(r.text for r in runs if r.href == uri)
        return self.on_link(uri, text)

    def code(self, text: str, language: str = "") -> Gtk.Widget:
        frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, css_classes=["code-block"])
        head = Gtk.Box(css_classes=["code-header"])
        head.append(Gtk.Label(label=language or _("Code"), xalign=0, hexpand=True))
        wrap_btn = Gtk.ToggleButton(icon_name="format-justify-left-symbolic", tooltip_text=_("Toggle word wrap"),
                                    css_classes=["flat"])
        head.append(wrap_btn)
        filename = code_filename(language)
        save = Gtk.Button(icon_name="document-save-symbolic", tooltip_text=_("Save as…"), css_classes=["flat"])
        save.connect("clicked", lambda b, txt=text, fn=filename: _save_text_dialog(b, txt, fn, b))
        head.append(save)
        copy = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text=_("Copy"), css_classes=["flat"])
        copy.connect("clicked", lambda b: (b.get_clipboard().set(text), b.set_icon_name("ward-check-symbolic")))
        head.append(copy)
        frame.append(head)
        view = None
        is_source = False
        if language and deps.have("source"):
            try:
                lang = _resolve_language(language)
                if lang is not None:
                    view = _source_view(text, language, self.dark, lang=lang)
                    is_source = True
            except Exception:
                view = None
        gutter = None
        if view is None:
            line_count = text.count("\n") + 1
            gutter = Gtk.Label(
                label="\n".join(str(i) for i in range(1, line_count + 1)),
                xalign=1, valign=Gtk.Align.START, selectable=False, css_classes=["code-gutter"],
            )
            code_lbl = Gtk.Label(label=text, xalign=0, valign=Gtk.Align.START, selectable=True,
                                 hexpand=True, css_classes=["message-code"])
            code_lbl.set_wrap(False)
            code_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
            row.append(gutter)
            row.append(code_lbl)
            sc = _CodeScroller(row, text)
            view = code_lbl
        else:
            sc = _CodeScroller(view, text)

        def on_wrap(btn: Gtk.ToggleButton) -> None:
            active = btn.get_active()
            if is_source:
                view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR if active else Gtk.WrapMode.NONE)
            else:
                view.set_wrap(active)
                if gutter is not None:
                    gutter.set_visible(not active)
            sc.set_policy(
                Gtk.PolicyType.NEVER if active else Gtk.PolicyType.AUTOMATIC,
                Gtk.PolicyType.NEVER,
            )

        wrap_btn.connect("toggled", on_wrap)
        frame.append(sc)
        return frame

    def math(self, text: str) -> Gtk.Widget:
        frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, css_classes=["message-math"])
        head = Gtk.Box(css_classes=["code-header"])
        head.append(Gtk.Label(label=_("Math"), xalign=0, hexpand=True))
        save = Gtk.Button(icon_name="document-save-symbolic", tooltip_text=_("Save as .tex…"), css_classes=["flat"])
        save.connect("clicked", lambda b, txt=text: _save_text_dialog(b, txt, "formula.tex", b))
        head.append(save)
        copy = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text=_("Copy LaTeX"), css_classes=["flat"])
        copy.connect("clicked", lambda b, txt=text: (
            b.get_clipboard().set(txt), b.set_icon_name("ward-check-symbolic")))
        head.append(copy)
        frame.append(head)

        ast = parse_latex(text)
        inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, halign=Gtk.Align.CENTER,
                        valign=Gtk.Align.CENTER, css_classes=["math-body"], spacing=2)
        inner.append(self._math_widget(ast))
        sc = Gtk.ScrolledWindow(vscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True,
                                propagate_natural_width=True)
        sc.set_child(inner)
        _forward_wheel_to_parent(sc)
        frame.append(sc)
        return frame

    @staticmethod
    def _has_layout_node(node: MathNode) -> bool:
        if isinstance(node, (MathFrac, MathBigOp, MathSqrt, MathMatrix)):
            return True
        if isinstance(node, MathSeq):
            return any(Renderer._has_layout_node(x) for x in node.items)
        if isinstance(node, MathSubSup):
            return (Renderer._has_layout_node(node.base)
                    or (node.sub is not None and Renderer._has_layout_node(node.sub))
                    or (node.sup is not None and Renderer._has_layout_node(node.sup)))
        return False

    def _math_label(self, node: MathNode, size: str | None = None) -> Gtk.Label:
        lbl = Gtk.Label(xalign=0.5, valign=Gtk.Align.CENTER, selectable=True, css_classes=["math-expr"])
        inner = _node_pango(node)
        if size:
            lbl.set_markup(f"<span font_family='serif' size='{size}'>{inner}</span>")
        else:
            lbl.set_markup(f"<span font_family='serif'>{inner}</span>")
        return lbl

    def _math_widget(self, node: MathNode, compact: bool = False) -> Gtk.Widget:
        if not self._has_layout_node(node):
            return self._math_label(node, size="small" if compact else None)
        if isinstance(node, MathSeq):
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, valign=Gtk.Align.CENTER, spacing=1)
            run: list[MathNode] = []

            def flush():
                if run:
                    box.append(self._math_label(MathSeq(list(run)), size="small" if compact else None))
                    run.clear()

            for item in node.items:
                if self._has_layout_node(item):
                    flush()
                    box.append(self._math_widget(item, compact=compact))
                else:
                    run.append(item)
            flush()
            return box
        if isinstance(node, MathFrac):
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER,
                          halign=Gtk.Align.CENTER, css_classes=["math-frac"])
            num_w = self._math_widget(node.num, compact=True)
            num_w.set_halign(Gtk.Align.CENTER)
            den_w = self._math_widget(node.den, compact=True)
            den_w.set_halign(Gtk.Align.CENTER)
            col.append(num_w)
            col.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL, css_classes=["math-frac-bar"]))
            col.append(den_w)
            return col
        if isinstance(node, MathBigOp):
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER,
                          halign=Gtk.Align.CENTER, css_classes=["math-bigop"])
            if node.sup is not None:
                sup_w = self._math_widget(node.sup, compact=True)
                sup_w.set_halign(Gtk.Align.CENTER)
                col.append(sup_w)
            sym = Gtk.Label(label=node.symbol, halign=Gtk.Align.CENTER, selectable=True,
                            css_classes=["math-bigop-text" if node.is_text else "math-bigop-sym"])
            col.append(sym)
            if node.sub is not None:
                sub_w = self._math_widget(node.sub, compact=True)
                sub_w.set_halign(Gtk.Align.CENTER)
                col.append(sub_w)
            return col
        if isinstance(node, MathSqrt):
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, valign=Gtk.Align.CENTER, spacing=0)
            if node.index is not None:
                idx = self._math_label(node.index, size="x-small")
                idx.set_valign(Gtk.Align.START)
                row.append(idx)
            row.append(Gtk.Label(label="√", valign=Gtk.Align.CENTER, css_classes=["math-sqrt-sym"]))
            rad_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, valign=Gtk.Align.CENTER,
                              css_classes=["math-sqrt-rad"])
            rad_box.append(self._math_widget(node.radicand, compact=compact))
            row.append(rad_box)
            return row
        if isinstance(node, MathMatrix):
            outer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, valign=Gtk.Align.CENTER, spacing=4)
            if node.left:
                outer.append(Gtk.Label(label=node.left, valign=Gtk.Align.CENTER, css_classes=["math-delim"]))
            grid = Gtk.Grid(column_spacing=12, row_spacing=4, valign=Gtk.Align.CENTER)
            for r_i, row_cells in enumerate(node.rows):
                for c_i, cell in enumerate(row_cells):
                    w = self._math_widget(cell, compact=compact)
                    w.set_halign(Gtk.Align.CENTER)
                    grid.attach(w, c_i, r_i, 1, 1)
            outer.append(grid)
            if node.right:
                outer.append(Gtk.Label(label=node.right, valign=Gtk.Align.CENTER, css_classes=["math-delim"]))
            return outer
        if isinstance(node, MathSubSup):
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, valign=Gtk.Align.CENTER, spacing=1)
            row.append(self._math_widget(node.base, compact=compact))
            scripts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
            if node.sup is not None:
                scripts.append(self._math_widget(node.sup, compact=True))
            if node.sub is not None:
                scripts.append(self._math_widget(node.sub, compact=True))
            row.append(scripts)
            return row
        return self._math_label(node, size="small" if compact else None)

    def table(self, t: Table) -> Gtk.Widget:
        frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, css_classes=["message-table"])
        head = Gtk.Box(css_classes=["code-header"])
        head.append(Gtk.Label(label=_("Table"), xalign=0, hexpand=True))
        csv_text = table_to_csv(t)
        save = Gtk.Button(icon_name="document-save-symbolic", tooltip_text=_("Save as CSV…"), css_classes=["flat"])
        save.connect("clicked", lambda b, txt=csv_text: _save_text_dialog(b, txt, "table.csv", b))
        head.append(save)
        copy = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text=_("Copy as CSV"), css_classes=["flat"])
        copy.connect("clicked", lambda b, txt=csv_text: (
            b.get_clipboard().set(txt), b.set_icon_name("ward-check-symbolic")))
        head.append(copy)
        frame.append(head)

        grid = Gtk.Grid(css_classes=["table-grid"], column_homogeneous=False)
        aligns = {"left": 0.0, "center": 0.5, "right": 1.0}
        dark = self.dark
        total_cells = len(t.header) + sum(len(row) for row in t.rows)
        eager_selectable = total_cells <= 60
        for c, cell in enumerate(t.header):
            align = aligns.get(t.align[c] if c < len(t.align) else "", 0.0)
            if len(cell) == 1 and not cell[0].styles and not cell[0].href:
                lbl = Gtk.Label(label=cell[0].text, xalign=align, hexpand=True,
                                selectable=eager_selectable, css_classes=["header"])
            else:
                lbl = Gtk.Label(xalign=align, hexpand=True, selectable=eager_selectable, css_classes=["header"])
                lbl.set_markup(markup(cell, dark=dark))
                if any(LINK in run.styles and run.href for run in cell):
                    lbl.connect("activate-link", self._link, cell)
                if self.on_code_copy is not None and any(CODE in run.styles for run in cell):
                    self._attach_inline_code(lbl, cell)
            grid.attach(lbl, c, 0, 1, 1)
        for r, row in enumerate(t.rows, start=1):
            row_cls = "row-odd" if (r % 2 == 0) else "row-even"
            for c, cell in enumerate(row):
                align = aligns.get(t.align[c] if c < len(t.align) else "", 0.0)
                if len(cell) == 1 and not cell[0].styles and not cell[0].href:
                    plain = cell[0].text
                    lbl = Gtk.Label(label=plain, xalign=align, hexpand=True, selectable=eager_selectable,
                                    ellipsize=Pango.EllipsizeMode.END, max_width_chars=60, css_classes=[row_cls])
                    if len(plain) > 60:
                        lbl.set_tooltip_text(plain)
                else:
                    lbl = Gtk.Label(xalign=align, hexpand=True, selectable=eager_selectable,
                                    ellipsize=Pango.EllipsizeMode.END, max_width_chars=60, css_classes=[row_cls])
                    lbl.set_markup(markup(cell, dark=dark))
                    if any(LINK in run.styles and run.href for run in cell):
                        lbl.connect("activate-link", self._link, cell)
                    if self.on_code_copy is not None and any(CODE in run.styles for run in cell):
                        self._attach_inline_code(lbl, cell)
                    if sum(len(run.text) for run in cell) > 60:
                        lbl.set_tooltip_text("".join(run.text for run in cell))
                grid.attach(lbl, c, r, 1, 1)
        if not eager_selectable:
            motion = Gtk.EventControllerMotion()

            def on_motion(_c, x, y) -> None:
                target = grid.pick(x, y, Gtk.PickFlags.DEFAULT)
                if isinstance(target, Gtk.Label) and not target.get_selectable():
                    target.set_selectable(True)

            motion.connect("motion", on_motion)
            grid.add_controller(motion)
        sc = Gtk.ScrolledWindow(vscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True,
                                propagate_natural_width=True)
        sc.set_child(grid)
        _forward_wheel_to_parent(sc)
        frame.append(sc)
        return frame


def _wheel_step(page_size: float) -> float:
    """How far one wheel detent scrolls, matching GtkScrolledWindow (page_size ** 2/3)."""
    if page_size <= 0:
        return 48.0
    return page_size ** (2.0 / 3.0)


def _forward_vertical_scroll(widget: Gtk.Widget, dy: float) -> bool:
    """Wheel events over a horizontal-only scroller should scroll the message list, not disappear.

    GTK 4.14 (the AppImage) drops an unconsumed vertical wheel event instead of handing it to the message
    list; newer GTK propagates it itself.  This is only installed for the older behaviour, see
    _wheel_needs_forwarding()."""
    parent = widget.get_parent()
    while parent is not None:
        if isinstance(parent, Gtk.ScrolledWindow):
            adjustment = parent.get_vadjustment()
            if adjustment is not None and adjustment.get_upper() > adjustment.get_page_size():
                step = _wheel_step(adjustment.get_page_size())
                value = adjustment.get_value() + dy * step
                value = max(adjustment.get_lower(), min(value, adjustment.get_upper() - adjustment.get_page_size()))
                adjustment.set_value(value)
                return True
        parent = parent.get_parent()
    return False


def _wheel_needs_forwarding() -> bool:
    """True when the running GTK still needs the manual hand-off to the message list.

    Forwarding it *and* letting GTK propagate it made the list jump about twice as far per detent, which
    is what made scrolling over an expanded code block feel so fast."""
    from .compat import GTK
    return GTK < (4, 16)


def _forward_wheel_to_parent(widget: Gtk.Widget) -> None:
    if not _wheel_needs_forwarding():
        return
    controller = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
    controller.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    controller.connect("scroll", lambda _c, _dx, dy: _forward_vertical_scroll(widget, dy))
    widget.add_controller(controller)


_MONO_FONT: Pango.FontDescription | None = None


def _longest_line_sample(text: str, limit: int = 160) -> str:
    if not text:
        return ""
    best = ""
    best_len = 0
    pos = 0
    n = len(text)
    while pos < n:
        nl = text.find("\n", pos)
        end = n if nl < 0 else nl
        line_len = end - pos
        if line_len > best_len:
            best_len = line_len
            best = text[pos:min(end, pos + limit)]
            if best_len >= limit:
                return best
        if nl < 0:
            break
        pos = nl + 1
    return best


class _CodeScroller(Gtk.ScrolledWindow):
    """Scrolls a code block sideways, but asks for the width of its longest line: a text view only knows its own
    natural width after a first layout, so bubbles would otherwise cut code off."""
    __gtype_name__ = "WardCodeScroller"

    def __init__(self, view: Gtk.Widget, text: str):
        global _MONO_FONT
        super().__init__(vscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True,
                         propagate_natural_width=True)
        self.set_child(view)
        _forward_wheel_to_parent(self)
        longest = _longest_line_sample(text)
        layout = view.create_pango_layout(longest)
        if _MONO_FONT is None:
            _MONO_FONT = Pango.FontDescription.from_string("monospace")
        layout.set_font_description(_MONO_FONT)
        self.want = min(layout.get_pixel_size()[0] + 28, 900)
        # never squeezed down to a few characters, while still fitting a phone-sized window
        self.set_min_content_width(min(self.want, 240))

    def do_measure(self, orientation, for_size):
        mn, nat, mb, nb = Gtk.ScrolledWindow.do_measure(self, orientation, for_size)
        if orientation == Gtk.Orientation.HORIZONTAL:
            return mn, max(nat, self.want), -1, -1     # a horizontal measure has no baseline
        return mn, nat, mb, nb


_lang_manager = None
_scheme_manager = None
_lang_cache: dict[str, object] = {}
_scheme_cache: dict[str, object] = {}


def _gtksource():
    import gi

    gi.require_version("GtkSource", "5")
    from gi.repository import GtkSource

    return GtkSource


def _resolve_language(language: str):
    global _lang_manager
    key = (language or "").strip().lower()
    if not key:
        return None
    if key in _lang_cache:
        return _lang_cache[key]
    if _lang_manager is None:
        _lang_manager = _gtksource().LanguageManager.get_default()
    lang = _lang_manager.get_language(key) or _lang_manager.guess_language("x." + key, None)
    _lang_cache[key] = lang
    return lang


def _get_style_scheme(dark: bool):
    global _scheme_manager
    name = "Adwaita-dark" if dark else "Adwaita"
    if name in _scheme_cache:
        return _scheme_cache[name]
    if _scheme_manager is None:
        _scheme_manager = _gtksource().StyleSchemeManager.get_default()
    scheme = _scheme_manager.get_scheme(name)
    _scheme_cache[name] = scheme
    return scheme


def _schedule_source_highlight(view, lang) -> None:
    def apply() -> bool:
        if view.get_parent() is None or view.get_root() is None:
            return False
        buf = view.get_buffer()
        if buf is None:
            return False
        buf.set_language(lang)
        buf.set_highlight_syntax(True)
        return False

    GLib.idle_add(apply, priority=GLib.PRIORITY_LOW)


def _source_view(text: str, language: str, dark: bool, lang=None, defer_highlight: bool = True):
    GtkSource = _gtksource()
    buf = GtkSource.Buffer()
    if hasattr(buf, "set_enable_undo"):
        buf.set_enable_undo(False)
    if lang is None and language:
        lang = _resolve_language(language)
    scheme = _get_style_scheme(dark)
    if scheme is not None:
        buf.set_style_scheme(scheme)
    buf.set_highlight_syntax(False)
    buf.set_text(text)
    view = GtkSource.View(buffer=buf, editable=False, cursor_visible=False, monospace=True,
                          show_line_numbers=True, wrap_mode=Gtk.WrapMode.NONE, css_classes=["message-code"])
    if lang is not None and len(text) <= _MAX_HIGHLIGHT_CHARS:
        if defer_highlight:
            _schedule_source_highlight(view, lang)
        else:
            buf.set_language(lang)
            buf.set_highlight_syntax(True)
    return view
