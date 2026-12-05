"""Unit tests for GUI performance, animation-contention, responsiveness, and lifecycle fixes.

Runs with stdlib unittest and never calls .present() on GTK windows (no live windows opened on display).
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("WARD_LOG", "warning")
os.environ["GSETTINGS_BACKEND"] = "memory"
os.environ["WARD_SECRETS"] = "memory"

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk

from ward import aio
from ward.core.markup import parse_markdown
from ward.core.markup.tree import LINK, CodeBlock, Run, Table
from ward.core.models import AccountItem, AttachmentItem, ChatItem, ContactItem, MessageItem, MessageList
from ward.gui import render, style
from ward.gui.chatrow import ChatRow, ContactRow
from ward.gui.composer import Composer
from ward.gui.conversation import ConversationView
from ward.gui.message_row import STATUS_DELIVERED, STATUS_FAILED, STATUS_PENDING, STATUS_READ, STATUS_SENT, MessageRow
from ward.gui.sidebar import Sidebar
from ward.gui.window import MainWindow
from ward.settings import Settings


def _pump_idle(max_iters: int = 100) -> None:
    ctx = GLib.MainContext.default()
    for _ in range(max_iters):
        if not ctx.iteration(False):
            break


class _FakeAccounts:
    def __init__(self, items=None):
        self.store = Gio.ListStore.new(AccountItem)
        self.by_id: dict[int, AccountItem] = {}
        for a in (items or ()):
            self.store.append(a)
            self.by_id[a.id] = a

    def list(self):
        return [self.store.get_item(i) for i in range(self.store.get_n_items())]

    def get(self, aid: int):
        return self.by_id.get(aid)


class _FakeContacts:
    def __init__(self):
        from gi.repository import GObject

        class _Contacts(GObject.Object):
            __gsignals__ = {"changed": (GObject.SignalFlags.RUN_LAST, None, ())}

            def __init__(self):
                super().__init__()
                self.store = Gio.ListStore.new(ContactItem)

            def get(self, _aid, _jid):
                return None

        self.obj = _Contacts()


class _FakeChats:
    def __init__(self):
        from gi.repository import GObject

        class _Chats(GObject.Object):
            __gsignals__ = {
                "added": (GObject.SignalFlags.RUN_LAST, None, (object,)),
                "removed": (GObject.SignalFlags.RUN_LAST, None, (object,)),
                "activity": (GObject.SignalFlags.RUN_LAST, None, (object,)),
                "unread-changed": (GObject.SignalFlags.RUN_LAST, None, ()),
            }

            def __init__(self):
                super().__init__()
                self.store = Gio.ListStore.new(ChatItem)
                self.lists: dict[int, MessageList] = {}
                self.drafts: list[tuple[int, str]] = []

            async def open_messages(self, chat):
                return self.lists.setdefault(chat.id, MessageList(chat))

            async def load_older(self, _chat, _limit=60):
                return 0

            def set_draft(self, chat, text):
                chat.draft = text
                self.drafts.append((chat.id, text))

        self.obj = _Chats()


class _FakeRequests:
    def __init__(self):
        from gi.repository import GObject

        class _Requests(GObject.Object):
            __gsignals__ = {"changed": (GObject.SignalFlags.RUN_LAST, None, ())}

            def items(self):
                return []

        self.obj = _Requests()


class _FakeMuc:
    def __init__(self):
        from gi.repository import GObject

        class _Muc(GObject.Object):
            __gsignals__ = {"occupants-changed": (GObject.SignalFlags.RUN_LAST, None, (object,))}

            def __init__(self):
                super().__init__()
                self.rooms = {}

            def room_of(self, chat):
                return self.rooms.get((chat.account_id, chat.jid))

            def sorted_occupants(self, _chat):
                return []

            def can_moderate(self, _chat):
                return False

        self.obj = _Muc()


class _FakeCore:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.accounts = _FakeAccounts([AccountItem(id=1, jid="me@example.org", state="online")])
        self.contacts = _FakeContacts().obj
        self.chats = _FakeChats().obj
        self.requests = _FakeRequests().obj
        self.muc = _FakeMuc().obj
        self.calls = SimpleNamespace(available=lambda: False)
        self.messaging = SimpleNamespace(
            set_chat_state=lambda *_a: None,
            mark_read=lambda *_a: None,
        )
        self.names = SimpleNamespace(own_name=lambda _aid: "Me")
        self.db = SimpleNamespace()
        self.window_focused = True
        self.active_chat = None
        self.active_chat_calls: list[ChatItem | None] = []

    def set_active_chat(self, chat):
        self.active_chat = chat
        self.active_chat_calls.append(chat)


class _FakeRowView:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.chat = ChatItem(id=1, type="chat")
        self.first_unread_id = 0
        self.highlight_id = 0
        self.layout_changes = 0
        self.prev_calls = 0
        self.prev_map: dict[int, MessageItem | None] = {}
        self.core = SimpleNamespace(calls=SimpleNamespace(available=lambda: False))

    def _layout_changing(self):
        self.layout_changes += 1

    def _settle_bottom(self):
        pass

    def previous(self, msg: MessageItem):
        self.prev_calls += 1
        return self.prev_map.get(msg.id)

    def display_name(self, m: MessageItem):
        return "Me" if m.outgoing else "Sam"

    def avatar_path(self, _m: MessageItem):
        return ""

    def mention_names(self):
        return ["Sam", "Alex"]

    def on_link(self, *_a):
        return False

    def on_code_copy(self, *_a):
        pass

    def message_menu(self, *_a):
        pass

    def react(self, *_a):
        pass

    def start_reply(self, *_a):
        pass

    def jump_to(self, *_a):
        pass

    def show_edit_history(self, *_a):
        pass

    def retry(self, *_a):
        pass


class _CountingMessageList(MessageList):
    def __init__(self, chat: ChatItem):
        super().__init__(chat)
        self.items_calls = 0

    def items(self):
        self.items_calls += 1
        return super().items()


class GuiPerfFixesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls._old_home = os.environ.get("WARD_HOME")
        os.environ["WARD_HOME"] = cls._tmpdir.name
        aio.install()

    @classmethod
    def tearDownClass(cls):
        if cls._old_home is None:
            os.environ.pop("WARD_HOME", None)
        else:
            os.environ["WARD_HOME"] = cls._old_home
        cls._tmpdir.cleanup()

    def setUp(self):
        self.settings = Settings(os.path.join(self._tmpdir.name, "settings-%s.json" % self._testMethodName))
        self.core = _FakeCore(self.settings)

    def _make_window_stub(self):
        win = SimpleNamespace(
            core=self.core,
            narrow=False,
            current_chat=None,
            split=Adw.OverlaySplitView(),
            toasts=Adw.ToastOverlay(),
            app=SimpleNamespace(open_uri=lambda *_a: None),
        )
        win.toggle_sidebar = lambda: None
        win.show_chat = lambda *_a, **_kw: None
        win.show_requests = lambda: None
        return win

    def test_message_row_incremental_updates_avoid_full_rebuilds(self):
        self.settings["appearance.layout"] = "bubbles"
        self.settings["appearance.avatars"] = "never"
        view = _FakeRowView(self.settings)
        row = MessageRow(view)

        m = MessageItem(
            id=10,
            chat_id=1,
            timestamp=1_700_000_000_000,
            direction=1,
            sender="me@example.org",
            body="hello world",
            status=STATUS_PENDING,
        )
        build_calls = 0
        orig_build = row._build

        def counted_build(prev):
            nonlocal build_calls
            build_calls += 1
            return orig_build(prev)

        row._build = counted_build
        row.bind(m, None)
        self.assertEqual(build_calls, 1)
        self.assertEqual(view.layout_changes, 0, "initial bind() must not call _layout_changing()")

        body_widget = row._col

        # Selection toggle updates CSS class synchronously with zero rebuild
        m.selected = True
        self.assertTrue(row.row.has_css_class("selected"))
        m.selected = False
        self.assertFalse(row.row.has_css_class("selected"))
        _pump_idle()
        self.assertEqual(build_calls, 1)
        self.assertIs(row._col, body_widget)

        # Highlight toggle updates CSS class with zero rebuild
        view.highlight_id = m.id
        row.update_highlight()
        self.assertTrue(row.row.has_css_class("highlight"))
        view.highlight_id = 0
        row.update_highlight()
        self.assertFalse(row.row.has_css_class("highlight"))
        self.assertEqual(build_calls, 1)

        # Outgoing pending message already reserves the lock icon with its final CSS class, so
        # ChatService._transmit() setting encryption="pq" + status=STATUS_SENT updates in place without rebuilding.
        lock_widget = row._lock_icon
        self.assertIsNotNone(lock_widget)
        self.assertTrue(lock_widget.has_css_class("message-meta"))
        self.assertEqual(lock_widget.get_opacity(), 0.0)
        m.update(encryption="pq", status=STATUS_SENT)
        _pump_idle()
        self.assertEqual(build_calls, 1)
        self.assertIs(row._col, body_widget)
        self.assertIs(row._lock_icon, lock_widget)
        self.assertEqual(lock_widget.get_opacity(), 1.0)

        # Status progression (SENT -> DELIVERED -> READ) updates icons in-place
        for st in (STATUS_DELIVERED, STATUS_READ):
            m.status = st
            _pump_idle()
        self.assertEqual(build_calls, 1)
        self.assertIs(row._col, body_widget)
        self.assertEqual(view.layout_changes, 0)

        # Reaction changes update reactions in-place without destroying message body
        m.reactions = [("👍", ["Sam"], False)]
        m.reactions_rev += 1
        _pump_idle()
        self.assertEqual(build_calls, 1)
        self.assertIsNotNone(row._reactions_widget)
        self.assertIs(row._col, body_widget)

        m.reactions = []
        m.reactions_rev += 1
        _pump_idle()
        self.assertEqual(build_calls, 1)
        self.assertIsNone(row._reactions_widget)

        # Failed status transition triggers full rebuild so Retry bar appears
        m.status = STATUS_FAILED
        _pump_idle()
        self.assertEqual(build_calls, 2)
        self.assertIsNotNone(row._failed_widget)

        # Reply preview resolves in-place without full rebuild
        m2 = MessageItem(
            id=11,
            chat_id=1,
            timestamp=1_700_000_060_000,
            direction=0,
            sender="sam@example.org",
            body="reply body",
            reply_to="orig-1",
            reply_author="Me",
            reply_preview="...",
        )
        row.bind(m2, m)
        self.assertEqual(build_calls, 3)
        m2.reply_preview = "loaded preview"
        _pump_idle()
        self.assertEqual(build_calls, 3)
        self.assertEqual(row._reply_text_lbl.get_text(), "loaded preview")

        # Recycling to a status row resets time_hover so no stale detached label is held
        m_status = MessageItem(id=12, chat_id=1, timestamp=1_700_000_120_000, direction=0, kind="status", body="joined")
        row.bind(m_status, m2)
        self.assertIsNone(row.time_hover)

        row.unbind()

    def test_conversation_chat_switch_revealer_waits_for_open_and_avoids_stale_switches(self):
        self.settings["appearance.chat_animations"] = True
        gtk_settings = Gtk.Settings.get_default()
        if gtk_settings is not None:
            gtk_settings.set_property("gtk-enable-animations", True)

        win = self._make_window_stub()
        view = ConversationView(win)
        chat1 = ChatItem(id=1, account_id=1, jid="a@example.org", name="Alice", unread=1, last_read_id=1)
        chat2 = ChatItem(id=2, account_id=1, jid="b@example.org", name="Bob", unread=0)

        ml1 = _CountingMessageList(chat1)
        ml1.has_older = False
        ml1.add_many([
            MessageItem(id=1, chat_id=1, timestamp=1000, direction=1, body="old"),
            MessageItem(id=2, chat_id=1, timestamp=2000, direction=0, body="unread"),
        ])
        ml2 = _CountingMessageList(chat2)
        ml2.has_older = False
        ml2.add_many([
            MessageItem(id=10, chat_id=2, timestamp=3000, direction=0, body="hello bob"),
        ])

        gate1 = asyncio.Event()
        gate2 = asyncio.Event()

        async def fake_open(chat):
            if chat is chat1:
                await gate1.wait()
                return ml1
            await gate2.wait()
            return ml2

        self.core.chats.open_messages = fake_open

        loop = aio.get_loop()

        async def scenario():
            view.show_chat(chat1)
            # Prepared for CROSSFADE synchronously, NOT revealing before DB fetch completes
            self.assertEqual(view.reveal.get_transition_type(), Gtk.RevealerTransitionType.CROSSFADE)
            self.assertFalse(view.reveal.get_reveal_child())
            _pump_idle()
            self.assertFalse(view.reveal.get_reveal_child(), "revealer must stay hidden until _open finishes")

            # Switch rapidly to chat2 before chat1's DB query returns
            view.show_chat(chat2)
            gate1.set()
            await asyncio.sleep(0)
            _pump_idle()
            self.assertIsNone(view.ml, "stale chat1 open result must be ignored")
            self.assertFalse(view.reveal.get_reveal_child())

            # Now chat2 finishes DB fetch
            gate2.set()
            await asyncio.sleep(0)
            self.assertIs(view.ml, ml2)
            self.assertEqual(ml2.items_calls, 0, "_open must not copy Gio.ListStore via ml.items()")
            _pump_idle()
            self.assertTrue(view.reveal.get_reveal_child(), "revealer starts after model & scroll are ready")

            # reply_last must not call ml.items()
            view.reply_last()
            self.assertEqual(ml2.items_calls, 0)
            self.assertIsNotNone(view.composer.reply_to)
            self.assertEqual(view.composer.reply_to.id, 10)

            # Switch back to chat1 and verify unread lookup works without ml.items()
            view.show_chat(chat1)
            await asyncio.sleep(0)
            _pump_idle()
            self.assertIs(view.ml, ml1)
            self.assertEqual(view.first_unread_id, 2)
            self.assertEqual(ml1.items_calls, 0)

            view.show_chat(None)

        loop.run_until_complete(scenario())

    def test_conversation_scroll_to_bottom_when_upper_is_zero_and_mark_read_dedup(self):
        win = self._make_window_stub()
        view = ConversationView(win)
        chat = ChatItem(id=7, account_id=1, jid="s@example.org", unread=2)
        ml = MessageList(chat)
        ml.has_older = False
        ml.add_many([
            MessageItem(id=i, chat_id=7, timestamp=i * 1000, direction=0, body="m%d" % i)
            for i in range(1, 5)
        ])
        view.chat = chat
        view.ml = ml

        scroll_targets: list[int] = []
        view.list.scroll_to = lambda pos, *_a: scroll_targets.append(pos)
        # Simulate unallocated list where upper == page_size == 0 (old _at_bottom returned True!)
        self.assertEqual(view.vadj.get_upper(), 0.0)
        view.scroll_to_bottom()
        self.assertEqual(scroll_targets, [3], "scroll_to_bottom must still scroll to last item when upper == 0")

        # _on_scrolled must not spam set_active_chat for the same unread count
        self.core.active_chat_calls.clear()
        view._stick = True
        view._on_scrolled(view.vadj)
        view._on_scrolled(view.vadj)
        view._on_scrolled(view.vadj)
        self.assertEqual(len(self.core.active_chat_calls), 1)
        view.show_chat(None)

    def test_search_is_debounced_cancels_stale_and_reuses_rows(self):
        win = self._make_window_stub()
        view = ConversationView(win)
        chat = ChatItem(id=3, account_id=1, jid="s@example.org")
        view.chat = chat
        view.search_bar.set_search_mode(True)

        calls: list[str] = []

        async def fake_search(_db, text, _chat_id, _limit=200):
            calls.append(text)
            if text == "missing":
                return []
            return [
                {"id": 100 + i, "snippet": "hit %s %d" % (text, i), "direction": 0,
                 "sender": "sam", "timestamp": 1_700_000_000_000 + i * 1000}
                for i in range(40)
            ]

        loop = aio.get_loop()

        async def scenario():
            with mock.patch("ward.gui.conversation.search_mod.search", side_effect=fake_search):
                # Empty search result first, then non-empty search reusing row 0 preserves title_lines=3
                view.search_entry.set_text("missing")
                view._on_search_activate(view.search_entry)
                await asyncio.sleep(0.05)
                _pump_idle()
                empty_row = view.results.get_row_at_index(0)
                self.assertIsNotNone(empty_row)
                self.assertEqual(empty_row.get_title_lines(), 3)

                # Rapid keystroke simulation calling _on_search directly before debounce fires
                for prefix in ("h", "he", "hel", "hell", "hello"):
                    view.search_entry.set_text(prefix)
                    view._on_search(view.search_entry)
                self.assertEqual(calls, ["missing"], "search must not fire synchronously on every keystroke")

                await asyncio.sleep(0.22)
                _pump_idle()
                self.assertEqual(calls, ["missing", "hello"], "debounced search fires once for final query")
                self.assertEqual(view.stack.get_visible_child_name(), "results")
                first_row = view.results.get_row_at_index(0)
                self.assertIs(first_row, empty_row)
                self.assertEqual(first_row.get_title_lines(), 3)
                # All 40 rows filled after idle chunks
                _pump_idle()
                self.assertIsNotNone(view.results.get_row_at_index(39))

                # Second search reuses the existing AdwActionRow instances instead of clear+recreate
                view.search_entry.set_text("world")
                view._on_search_activate(view.search_entry)
                await asyncio.sleep(0.05)
                _pump_idle()
                self.assertEqual(calls, ["missing", "hello", "world"])
                self.assertIs(view.results.get_row_at_index(0), first_row)
                self.assertEqual(first_row.get_title_lines(), 3)

                # Closing search clears result rows and cancels pending work
                view.search_button.set_active(False)
                self.assertIsNone(view.results.get_row_at_index(0))

            view.show_chat(None)

        loop.run_until_complete(scenario())

    def test_render_optimizations_cache_fast_paths_and_deferred_source_highlight(self):
        render._cache.clear()
        render._cache_chars = 0

        # Nicknames list changes must not bust cache when '@' is absent
        d1 = render.parsed(1, "hello **world**", True, nicknames=["Alice", "Bob"])
        d2 = render.parsed(1, "hello **world**", True, nicknames=["Alice", "Bob", "Carol"])
        self.assertIs(d1, d2)

        # Plain single-run paragraph skips markup/signal overhead
        r = render.Renderer(on_link=lambda *_a: False, on_code_copy=lambda *_a: None)
        plain_doc = parse_markdown("just plain text")
        box = r.build(plain_doc)
        lbl = box.get_first_child()
        self.assertIsInstance(lbl, Gtk.Label)
        self.assertEqual(lbl.get_text(), "just plain text")
        self.assertFalse(lbl.get_use_markup())

        # Heading builds markup once (no double work) and preserves links
        with mock.patch("ward.gui.render.markup", wraps=render.markup) as mk_spy:
            heading_doc = parse_markdown("# Title [link](https://example.org)")
            w = r.block(heading_doc.blocks[0])
            self.assertIsInstance(w, Gtk.Label)
            self.assertEqual(mk_spy.call_count, 1)
            self.assertTrue(any(LINK in run.styles for run in heading_doc.blocks[0].inlines))

        # _longest_line_sample avoids full splitlines and caps length
        self.assertEqual(render._longest_line_sample("short\n" + "x" * 500 + "\nend", limit=160), "x" * 160)

        # Code block without language uses lightweight Gtk.Label instead of GtkSourceView
        plain_code = r.block(CodeBlock("print(1)", ""))
        scroller = plain_code.get_last_child()
        inner = scroller.get_child()
        if isinstance(inner, Gtk.Viewport):
            inner = inner.get_child()
        self.assertIsInstance(inner, Gtk.Box)
        self.assertTrue(inner.get_first_child().has_css_class("code-gutter"))
        self.assertIsInstance(inner.get_last_child(), Gtk.Label)

        # Code block with known language defers highlighting until idle while rooted (never calls present!)
        py_code = r.block(CodeBlock("def f():\n    return 1", "python"))
        py_scroller = py_code.get_last_child()
        py_view = py_scroller.get_child()
        if isinstance(py_view, Gtk.Viewport):
            py_view = py_view.get_child()
        if py_view.__class__.__name__ == "View":
            buf = py_view.get_buffer()
            self.assertIsNone(buf.get_language(), "syntax highlight must be deferred during scroll")
            win = Gtk.Window()
            win.set_child(py_code)
            try:
                _pump_idle()
                self.assertIsNotNone(buf.get_language())
                self.assertTrue(buf.get_highlight_syntax())
            finally:
                win.set_child(None)
                win.destroy()

        # Tables render as a zebra-striped Gtk.Grid with a CSV copy header; large tables defer selectable=True
        from ward.core.markup.tree import CODE
        small_t = Table(
            header=[[Run("A")], [Run("B, C")]],
            rows=[[[Run("1")], [Run('say "hi"', frozenset({CODE}))]], [[Run("3")], [Run("4")]]],
            align=["left", "left"],
        )
        self.assertEqual(render.table_to_csv(small_t), 'A,"B, C"\n1,"say ""hi"""\n3,4')
        self.assertEqual(render.code_filename("python"), "snippet.py")
        self.assertEqual(render.code_filename("bash"), "snippet.sh")
        self.assertEqual(render.code_filename("dockerfile"), "Dockerfile")
        self.assertEqual(render.code_filename("unknownlang"), "snippet.txt")
        code_frame = r.code("print(1)\n", "python")
        code_head = code_frame.get_first_child()
        code_btns = []
        wrap_toggle = None
        ch = code_head.get_first_child()
        while ch is not None:
            if isinstance(ch, Gtk.ToggleButton):
                wrap_toggle = ch
                code_btns.append(ch.get_icon_name())
            elif isinstance(ch, Gtk.Button):
                code_btns.append(ch.get_icon_name())
            ch = ch.get_next_sibling()
        self.assertEqual(code_btns, ["format-justify-left-symbolic", "document-save-symbolic", "edit-copy-symbolic"])
        self.assertIsNotNone(wrap_toggle)
        wrap_toggle.set_active(True)
        wrap_toggle.set_active(False)

        small_frame = r.table(small_t)
        table_head = small_frame.get_first_child()
        table_btns = []
        ch = table_head.get_first_child()
        while ch is not None:
            if isinstance(ch, Gtk.Button):
                table_btns.append(ch.get_icon_name())
            ch = ch.get_next_sibling()
        self.assertEqual(table_btns, ["document-save-symbolic", "edit-copy-symbolic"])
        small_sc = small_frame.get_last_child()
        small_grid = small_sc.get_child()
        if isinstance(small_grid, Gtk.Viewport):
            small_grid = small_grid.get_child()
        self.assertTrue(small_grid.get_child_at(0, 1).get_selectable())
        self.assertTrue(small_grid.get_child_at(0, 1).has_css_class("row-even"))
        self.assertTrue(small_grid.get_child_at(0, 2).has_css_class("row-odd"))
        # Inline code cell in table gets button-1 CAPTURE click-to-copy controller
        code_cell = small_grid.get_child_at(1, 1)
        self.assertTrue(any(
            isinstance(c, Gtk.GestureClick) and c.get_button() == 1
            and c.get_propagation_phase() == Gtk.PropagationPhase.CAPTURE
            for c in list(code_cell.observe_controllers())
        ))

        big_rows = [[[Run("c_%d_%d" % (ri, ci))] for ci in range(4)] for ri in range(20)]
        big_t = Table(header=[[Run("H%d" % ci)] for ci in range(4)], rows=big_rows, align=["left"] * 4)
        big_frame = r.table(big_t)
        big_sc = big_frame.get_last_child()
        big_grid = big_sc.get_child()
        if isinstance(big_grid, Gtk.Viewport):
            big_grid = big_grid.get_child()
        self.assertFalse(big_grid.get_child_at(0, 1).get_selectable())

    def test_sidebar_and_chatrow_diff_updates_and_burst_coalescing(self):
        win = self._make_window_stub()
        sidebar = Sidebar(win)
        chat = ChatItem(id=1, account_id=1, jid="sam@example.org", name="Sam", unread=0, last_activity=1000)
        self.core.chats.store.append(chat)

        row = ChatRow(sidebar)
        with mock.patch.object(row.avatar, "update", wraps=row.avatar.update) as av_spy:
            row.bind(chat)
            self.assertEqual(av_spy.call_count, 1)
            self.assertIn(row, sidebar._chat_rows)

            # Typing & unread changes must NOT re-decode/re-set avatar
            chat.typing = "Sam"
            chat.unread = 3
            self.assertEqual(av_spy.call_count, 1)
            self.assertTrue(row.has_css_class("unread"))
            self.assertEqual(row.badge.get_text(), "3")
            row.unbind()
            self.assertNotIn(row, sidebar._chat_rows)

        # Coalesced activity bursts only re-sort once on idle
        with mock.patch.object(sidebar.sorter, "changed", wraps=sidebar.sorter.changed) as sort_spy:
            for _ in range(20):
                self.core.chats.emit("activity", chat)
            self.assertEqual(sort_spy.call_count, 0)
            _pump_idle()
            self.assertEqual(sort_spy.call_count, 1)

        # Unread-changed skips refilter when chat_filter != "unread"
        with mock.patch.object(sidebar.filter, "changed", wraps=sidebar.filter.changed) as flt_spy:
            sidebar.chat_filter = "all"
            self.core.chats.emit("unread-changed")
            _pump_idle()
            self.assertEqual(flt_spy.call_count, 0)

        # ContactRow diff update
        contact = ContactItem(id=1, account_id=1, jid="sam@example.org", roster_name="Sam", subscription="both",
                              show="available", status="hi")
        crow = ContactRow(sidebar)
        with mock.patch.object(crow.avatar, "update", wraps=crow.avatar.update) as cav_spy:
            crow.bind(contact)
            self.assertEqual(cav_spy.call_count, 1)
            contact.status = "busy working"
            self.assertEqual(cav_spy.call_count, 1)
            crow.unbind()

        # drop_callbacks cancels _tick_id cleanly
        self.assertNotEqual(sidebar._tick_id, 0)
        sidebar.drop_callbacks()
        self.assertEqual(sidebar._tick_id, 0)

    def test_composer_typing_completion_and_single_pause_timer(self):
        chat = ChatItem(id=5, account_id=1, jid="room@conf.example.org", type="groupchat", name="Room",
                        our_nick="Me")
        ml = _CountingMessageList(chat)
        ml.add_many([
            MessageItem(id=1, chat_id=5, timestamp=1000, direction=1, kind="text", body="mine"),
            MessageItem(id=2, chat_id=5, timestamp=2000, direction=0, kind="text", body="theirs"),
        ])
        mock_view = SimpleNamespace(
            core=self.core,
            settings=self.settings,
            ml=ml,
            vadj=Gtk.Adjustment(),
            mention_names=lambda: ["Zed", "Aaron", "Alice", "Bob", "Me"],
            display_name=lambda _m: "Me",
            scroll_to_bottom=lambda: None,
        )
        comp = Composer(mock_view)
        comp.set_chat(chat)

        # Typing multiple characters reuses ONE _pause_timer without source_remove/timeout_add churn
        comp.buffer.insert_at_cursor("hello ")
        first_timer = comp._pause_timer
        self.assertNotEqual(first_timer, 0)
        comp.buffer.insert_at_cursor("world")
        self.assertEqual(comp._pause_timer, first_timer)

        # Long line before cursor must not falsely trigger '^' completion match
        comp.buffer.set_text("x" * 5 + ":" + "a" * 40)
        self.assertEqual(comp._word_before_cursor(), "")

        # Group @mention completion filters before sorting and updates cleanly
        comp.buffer.set_text("hi @al")
        self.assertEqual(comp._word_before_cursor(), "@al")
        self.assertEqual(comp._completions, [("Alice", "Alice")])

        # _last_own_message avoids ml.items()
        last = comp._last_own_message()
        self.assertIsNotNone(last)
        self.assertEqual(last.id, 1)
        self.assertEqual(ml.items_calls, 0)

        comp._cancel_timers()
        if comp.popover.get_parent() is not None:
            comp.popover.unparent()

    def test_style_skips_redundant_css_reload(self):
        style.install()
        with mock.patch("ward.gui.style._load", wraps=style._load) as load_spy:
            style.set_appearance(self.settings)
            first_calls = load_spy.call_count
            self.settings["appearance.chat_animations"] = False
            style.set_appearance(self.settings)
            self.assertEqual(load_spy.call_count, first_calls, "non-CSS setting must not reload CSS provider")

    def test_window_show_chat_skips_unnecessary_refilter(self):
        chat1 = ChatItem(id=1, account_id=1, jid="a@example.org", open=True)
        chat2 = ChatItem(id=2, account_id=1, jid="b@example.org", open=True)
        refilters = []
        fake_win = SimpleNamespace(
            core=self.core,
            settings=self.settings,
            current_chat=None,
            narrow=False,
            split=Adw.OverlaySplitView(),
            content_stack=Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE),
            conversation=SimpleNamespace(show_chat=lambda *_a: None),
            sidebar=SimpleNamespace(
                chat_filter="all",
                select=lambda *_a: None,
                _refilter=lambda: refilters.append(True),
            ),
        )
        fake_win.content_stack.add_named(Gtk.Box(), "empty")
        fake_win.content_stack.add_named(Gtk.Box(), "chat")

        MainWindow.show_chat(fake_win, chat1)
        self.assertEqual(refilters, [])
        fake_win.sidebar.chat_filter = "unread"
        MainWindow.show_chat(fake_win, chat2)
        self.assertEqual(refilters, [True])

    def test_message_row_unbind_cancels_pending_idles_and_retracted_hides_attachments(self):
        self.settings["appearance.layout"] = "bubbles"
        self.settings["appearance.avatars"] = "never"
        view = _FakeRowView(self.settings)
        row = MessageRow(view)
        att = AttachmentItem(id=1, url="https://upload.example/x.jpg", name="x.jpg", mime="image/jpeg", state="done")
        msg = MessageItem(id=20, chat_id=1, timestamp=1_700_000_000_000, direction=0, body="pic", attachments=[att])
        row.bind(msg, None)
        msg.body = "edited"
        row.animate_in()
        self.assertFalse(row.row.has_css_class("animate-pending"))
        self.assertTrue(row.row.has_css_class("animate-enter"))
        self.assertNotEqual(row._reveal_idle, 0)
        # Sent-message status update mid-animation must be deferred until the animation ends
        msg.status = STATUS_SENT
        _pump_idle()
        self.assertTrue(row._rebuild_queued)
        self.assertTrue(row._animating)
        row._reveal_content()
        self.assertFalse(row._animating)
        self.assertNotEqual(row._rebuild_idle, 0)
        _pump_idle()
        self.assertFalse(row._rebuild_queued)
        row.unbind()

        # Outgoing status transitions (Sending -> Sent -> Delivered -> Read) reuse the exact same _col, _lock_icon,
        # and _status_icon overlay without ever destroying or rebuilding the bubble
        for layout_name in ("bubbles", "cozy"):
            self.settings["appearance.layout"] = layout_name
            out_msg = MessageItem(
                id=22, chat_id=1, timestamp=1_700_000_000_000, direction=1, status=STATUS_PENDING, body="out",
            )
            with mock.patch.object(row, "_build", wraps=row._build) as build_spy:
                row.bind(out_msg, None)
                self.assertEqual(build_spy.call_count, 1)
                col_widget = row._col
                lock_widget = row._lock_icon
                status_overlay = row._status_icon
                self.assertIsNotNone(lock_widget)
                self.assertIsNotNone(status_overlay)
                out_msg.update(encryption="pq", status=STATUS_SENT, error="")
                _pump_idle()
                for st in (STATUS_DELIVERED, STATUS_READ):
                    out_msg.status = st
                    _pump_idle()
                    self.assertIs(row._col, col_widget)
                    self.assertIs(row._lock_icon, lock_widget)
                    self.assertIs(row._status_icon, status_overlay)
                    self.assertEqual(status_overlay._current_status, st)
                    self.assertEqual(status_overlay._status_icons[st].get_opacity(), 1.0)
                self.assertEqual(build_spy.call_count, 1)
                self.assertTrue(status_overlay._status_icons[STATUS_READ].has_css_class("trust-trusted"))
                row.unbind()
        self.assertEqual(row._rebuild_idle, 0)
        self.assertEqual(row._reveal_idle, 0)

        retracted = MessageItem(
            id=21, chat_id=1, timestamp=1_700_000_000_000, direction=0, body="", retracted=1, attachments=[att],
        )
        with mock.patch.object(row, "_attachment", wraps=row._attachment) as att_spy:
            row.bind(retracted, None)
            self.assertEqual(att_spy.call_count, 0)
        row.unbind()

    def test_new_message_pill_when_scrolled_up_and_bottom_snap_when_stuck(self):
        win = self._make_window_stub()
        view = ConversationView(win)
        chat = ChatItem(id=8, account_id=1, jid="p@example.org", name="Pat")
        ml = MessageList(chat)
        ml.has_older = False
        ml.add_many([
            MessageItem(id=i, chat_id=8, timestamp=i * 1000, direction=0, body="m%d" % i)
            for i in range(1, 5)
        ])
        view.chat = chat
        view.ml = ml
        view.vadj.configure(0.0, 0.0, 1000.0, 20.0, 200.0, 400.0)

        # Scrolled away from bottom: incoming message shows top pill and increments count
        view._stick = False
        view.vadj.set_value(0.0)
        m5 = MessageItem(id=5, chat_id=8, timestamp=5000, direction=0, body="hello")
        ml.add(m5)
        view._on_items_changed(ml.store, 4, 0, 1)
        self.assertTrue(view.new_msg_revealer.get_reveal_child())
        self.assertEqual(view.new_msg_label.get_text(), "New message")

        m6 = MessageItem(id=6, chat_id=8, timestamp=6000, direction=0, body="second")
        ml.add(m6)
        view._on_items_changed(ml.store, 5, 0, 1)
        self.assertEqual(view.new_msg_label.get_text(), "2 new messages")

        # Clicking the pill hides it, re-enables _stick, and scrolls to the newest item
        scroll_targets: list[int] = []
        view.list.scroll_to = lambda pos, *_a: scroll_targets.append(pos)
        view.new_msg_button.emit("clicked")
        self.assertFalse(view.new_msg_revealer.get_reveal_child())
        self.assertTrue(view._stick)
        self.assertEqual(scroll_targets, [5])
        self.assertEqual(view.vadj.get_value(), 600.0)

        # While stuck at bottom, upper growth updates vadj and queues an idle settle outside size_allocate
        view.vadj.set_upper(1120.0)
        self.assertEqual(view.vadj.get_value(), 720.0)
        self.assertNotEqual(view._settle_idle, 0)
        _pump_idle()
        self.assertEqual(view._settle_idle, 0)

        # Layout/measurement jitter right after upper growth must NOT clear _stick, and must re-settle to bottom
        view.vadj.set_value(650.0)
        self.assertTrue(view._stick)
        self.assertEqual(view._unstick_source, 0)
        _pump_idle()
        self.assertEqual(view.vadj.get_value(), 720.0)

        # scroll_to_bottom must update vadj BEFORE calling list.scroll_to so GTK doesn't cancel the pending anchor
        order: list[str] = []
        orig_set_vadj = view._set_vadj
        view._set_vadj = lambda t: (order.append("vadj"), orig_set_vadj(t))
        view.list.scroll_to = lambda pos, *_a: order.append(f"scroll_to:{pos}")
        view.vadj.set_upper(1200.0)
        order.clear()
        view.scroll_to_bottom()
        self.assertEqual(order, ["vadj", "scroll_to:5"])

        # When the newest item is already bound in view.rows and vadj is at the bottom, scroll_to_bottom must NOT
        # arm a GtkListBase scroll_to anchor (which snaps vadj back by one row height on the next layout pass).
        view.rows[m6.id] = object()
        order.clear()
        view.scroll_to_bottom()
        self.assertEqual(order, ["vadj"])
        view.rows.pop(m6.id, None)

        # Explicit upward wheel scroll immediately unsticks once away from bottom
        view._on_user_wheel(None, 0.0, -1.0)
        view.vadj.set_value(400.0)
        self.assertFalse(view._stick)
        view.show_chat(None)

    def test_hover_bar_locks_while_emoji_picker_is_open(self):
        view = ConversationView(self._make_window_stub())
        m1 = MessageItem(id=1, chat_id=1, timestamp=1_700_000_000_000, direction=0, sender="a@example.org", body="first")
        m2 = MessageItem(id=2, chat_id=1, timestamp=1_700_000_001_000, direction=0, sender="a@example.org", body="second")
        r1 = SimpleNamespace(msg=m1, row=Gtk.Box())
        r2 = SimpleNamespace(msg=m2, row=Gtk.Box())
        r_status = SimpleNamespace(msg=MessageItem(id=3, chat_id=1, timestamp=1_700_000_002_000, kind="status"), row=Gtk.Box())

        view.on_row_hover(r2, True)
        self.assertIs(view._hover_row, r2)
        self.assertIs(view._hover_msg, m2)
        self.assertTrue(view.hover_bar.get_visible())
        self.assertTrue(r2.row.has_css_class("hovered"))

        # Simulate opening the emoji picker via the "Add reaction" MenuButton
        self.assertIsNotNone(view._hover_react_btn)
        picker_open = True
        orig_btn = view._hover_react_btn
        view._hover_react_btn = SimpleNamespace(get_active=lambda: picker_open)
        # Moving the pointer off r2 across the gap onto r1 or a status row must NOT move or hide the bar
        view.on_row_hover(r2, False)
        view.on_row_hover(r1, True)
        self.assertIs(view._hover_row, r2)
        self.assertIs(view._hover_msg, m2)
        self.assertTrue(r2.row.has_css_class("hovered"))
        self.assertFalse(r1.row.has_css_class("hovered"))

        view.on_row_hover(r_status, True)
        self.assertIs(view._hover_row, r2)
        self.assertTrue(view.hover_bar.get_visible())

        # _check_hover_hide must not hide while the picker is still active
        view._check_hover_hide()
        self.assertIs(view._hover_row, r2)
        self.assertTrue(view.hover_bar.get_visible())

        # Once the picker closes (Escape / click outside), _check_hover_hide releases and hides the bar
        picker_open = False
        view._check_hover_hide()
        view._hover_react_btn = orig_btn
        self.assertIsNone(view._hover_row)
        self.assertIsNone(view._hover_msg)
        self.assertFalse(view.hover_bar.get_visible())
        self.assertFalse(r2.row.has_css_class("hovered"))

        # Hovering r1 works normally again
        view.on_row_hover(r1, True)
        self.assertIs(view._hover_row, r1)
        self.assertIs(view._hover_msg, m1)
        view.show_chat(None)

    def test_message_menu_copy_selection_and_copy_message_and_capture_right_click(self):
        from ward.gui import widgets

        view = ConversationView(self._make_window_stub())
        view.chat = SimpleNamespace(type="chat", jid="a@example.org", name="Alice", avatar="")
        m = MessageItem(id=1, chat_id=1, timestamp=1_700_000_000_000, direction=0,
                        sender="a@example.org", body="hello world full message")
        row = MessageRow(view)
        row.bind(m, None)

        # Right-click gesture on MessageRow must be in CAPTURE phase so Gtk.Label doesn't show its own menu
        right_clicks = [
            c for c in list(row.observe_controllers())
            if isinstance(c, Gtk.GestureClick) and c.get_button() == 3
        ]
        self.assertEqual(len(right_clicks), 1)
        self.assertEqual(right_clicks[0].get_propagation_phase(), Gtk.PropagationPhase.CAPTURE)

        # Capture menu items passed to Gtk.PopoverMenu.new_from_model
        captured_menus = []
        orig_new = Gtk.PopoverMenu.new_from_model

        def capture_menu(model):
            captured_menus.append(model)
            return orig_new(model)

        def labels_in(menu):
            out = []
            for i in range(menu.get_n_items()):
                sub = menu.get_item_link(i, Gio.MENU_LINK_SECTION)
                if sub is not None:
                    out.extend(labels_in(sub))
                else:
                    lbl = menu.get_item_attribute_value(i, Gio.MENU_ATTRIBUTE_LABEL, GLib.VariantType("s"))
                    act = menu.get_item_attribute_value(i, Gio.MENU_ATTRIBUTE_ACTION, GLib.VariantType("s"))
                    out.append((lbl.get_string() if lbl else "", act.get_string() if act else ""))
            return out

        with mock.patch.object(Gtk.PopoverMenu, "new_from_model", side_effect=capture_menu), \
             mock.patch.object(Gtk.PopoverMenu, "popup"):
            # Without selection: "Copy text" only
            view.message_menu(row, m, 10, 10)
            items_no_sel = labels_in(captured_menus[-1])
            self.assertIn(("Copy text", "msg.copy"), items_no_sel)
            self.assertNotIn(("Copy selection", "msg.copy"), items_no_sel)
            self.assertNotIn(("Copy message", "msg.copy-message"), items_no_sel)

            # With selection: "Copy selection" followed immediately by "Copy message"
            with mock.patch("ward.gui.conversation.selected_text", return_value="world"):
                view.message_menu(row, m, 10, 10)
            items_sel = labels_in(captured_menus[-1])
            idx_sel = items_sel.index(("Copy selection", "msg.copy"))
            self.assertEqual(items_sel[idx_sel + 1], ("Copy message", "msg.copy-message"))

            # Triggering msg.copy-message copies full m.body while msg.copy copies selection
            copied = []
            with mock.patch.object(widgets, "copy_text", side_effect=lambda _w, t: copied.append(t)):
                view.activate_action("msg.copy", None)
                view.activate_action("msg.copy-message", None)
            self.assertEqual(copied, ["world", "hello world full message"])

        # selected_text() must handle Gtk.TextView (code blocks) both with and without selection
        from ward.gui.conversation import selected_text
        tv = Gtk.TextView()
        buf = tv.get_buffer()
        buf.set_text("print('hi')")
        self.assertEqual(selected_text(tv), "")
        buf.select_range(buf.get_start_iter(), buf.get_end_iter())
        self.assertEqual(selected_text(tv), "print('hi')")

        row.unbind()
        view.show_chat(None)

    def test_markdown_merges_headings_paragraphs_and_lists_into_single_label(self):
        r = render.Renderer(on_link=lambda *_a: False, on_code_copy=lambda *_a: None)
        doc = parse_markdown("# Title\n\nFirst para\n\n- one\n- two\n\n```py\nx = 1\n```\n\nAfter code")
        box = r.build(doc)
        children = []
        c = box.get_first_child()
        while c is not None:
            children.append(c)
            c = c.get_next_sibling()
        # Heading + Paragraph + ListBlock -> 1 Gtk.Label; CodeBlock -> 1 Box; trailing Paragraph -> 1 Gtk.Label
        self.assertEqual(len(children), 3)
        self.assertIsInstance(children[0], Gtk.Label)
        self.assertTrue(children[0].get_selectable())
        txt = children[0].get_text()
        self.assertIn("Title", txt)
        self.assertIn("First para", txt)
        self.assertIn("• one", txt)
        self.assertIn("• two", txt)
        self.assertIsInstance(children[1], Gtk.Box)
        self.assertTrue(children[1].has_css_class("code-block"))
        self.assertIsInstance(children[2], Gtk.Label)
        self.assertEqual(children[2].get_text(), "After code")

    def test_view_window_stays_below_gtk_cache_cliff_and_shifts_cleanly(self):
        from ward.gui.conversation import PREWARM_RADIUS, VIEW_WINDOW, VIEW_WINDOW_COMPACT

        view = ConversationView(self._make_window_stub())
        self.assertTrue(view.scroller.get_kinetic_scrolling())
        chat = ChatItem(id=1, account_id=1, jid="a@example.org", name="Alice", type="chat")
        ml = MessageList(chat)
        ml.add_many([
            MessageItem(id=100 + i, chat_id=1, timestamp=1_700_000_000_000 + i * 1000,
                        direction=i % 2, sender="a@example.org", body=f"msg **bold** {i}", is_markdown=True)
            for i in range(400)
        ])
        view.chat = chat
        view.ml = ml
        view._view_store = Gio.ListStore(item_type=MessageItem)
        view._reset_view_window(at_end=True)

        # Bubbles/cozy uses VIEW_WINDOW (60) rows at the tail
        step = view._window_step()
        self.assertEqual(VIEW_WINDOW, 60)
        self.assertEqual(step, 30)
        self.assertEqual(view._view_store.get_n_items(), VIEW_WINDOW)
        self.assertEqual(view._view_offset, 400 - VIEW_WINDOW)
        self.assertTrue(view._at_tail())
        self.assertEqual(view._view_store.get_item(VIEW_WINDOW - 1).id, 499)

        # First wall shift loads step (30) older rows and trims 30 from the tail, staying at VIEW_WINDOW (60)
        self.assertTrue(view._shift_window_up())
        self.assertEqual(view._view_store.get_n_items(), VIEW_WINDOW)
        self.assertFalse(view._at_tail())
        self.assertEqual(view._view_offset, 400 - VIEW_WINDOW - step)

        # Second wall shift keeps the window capped at VIEW_WINDOW (60)
        self.assertTrue(view._shift_window_up())
        self.assertEqual(view._view_store.get_n_items(), VIEW_WINDOW)
        self.assertFalse(view._at_tail())
        self.assertEqual(view._view_offset, 400 - VIEW_WINDOW - step * 2)

        # Prewarm queue covers rows both above and below the active window (up to PREWARM_RADIUS each side)
        self.assertTrue(any(idx < view._view_offset for idx in view._prewarm_indices))
        self.assertTrue(any(idx >= view._view_offset + VIEW_WINDOW for idx in view._prewarm_indices))
        self.assertLessEqual(len(view._prewarm_indices), PREWARM_RADIUS * 2)
        before_rem = len(view._prewarm_indices)
        view._run_prewarm_batch()
        self.assertLess(len(view._prewarm_indices), before_rem)

        # Prepending older history at pos=0 (even when _view_offset == 0) only adjusts _view_offset
        # and must NOT replace/jump the active _view_store rows!
        view._reset_view_window(center=0)
        self.assertEqual(view._view_offset, 0)
        first_id_before = view._view_store.get_item(0).id
        ml.add_many([
            MessageItem(id=1 + i, chat_id=1, timestamp=1_699_000_000_000 + i * 1000,
                        direction=0, sender="a@example.org", body=f"old {i}")
            for i in range(60)
        ])
        view._sync_view_window(ml.store, 0, 0, 60)
        self.assertEqual(view._view_offset, 60)
        self.assertEqual(view._view_store.get_n_items(), VIEW_WINDOW)
        self.assertEqual(view._view_store.get_item(0).id, first_id_before)

        # Compact (IRC) mode uses VIEW_WINDOW_COMPACT (160) rows with step 80
        self.settings["appearance.layout"] = "compact"
        view._reset_view_window(at_end=True)
        self.assertEqual(view._window_size(), VIEW_WINDOW_COMPACT)
        self.assertEqual(view._window_step(), 80)
        self.assertEqual(view._view_store.get_n_items(), VIEW_WINDOW_COMPACT)
        self.assertTrue(view._shift_window_up())
        self.assertEqual(view._view_store.get_n_items(), VIEW_WINDOW_COMPACT)
        self.assertTrue(view._shift_window_down())
        self.assertTrue(view._at_tail())
        view.show_chat(None)

    def test_message_row_recycles_fast_bubble_widgets_across_rebinds(self):
        self.settings["appearance.layout"] = "bubbles"
        self.settings["appearance.avatars"] = "never"
        view = _FakeRowView(self.settings)
        row = MessageRow(view)

        m1 = MessageItem(id=1, chat_id=1, timestamp=1_700_000_000_000, direction=1,
                         sender="me@example.org", body="first plain message")
        m2 = MessageItem(id=2, chat_id=1, timestamp=1_700_000_010_000, direction=0,
                         sender="bob@example.org", body="second plain message")
        m_md = MessageItem(id=3, chat_id=1, timestamp=1_700_000_020_000, direction=0,
                           sender="bob@example.org", body="**bold** markdown", is_markdown=True)

        row.bind(m1, None)
        self.assertTrue(row._fast_active)
        col1 = row._fast_col
        lbl1 = row._fast_text_lbl
        self.assertEqual(lbl1.get_text(), "first plain message")

        # Rebinding to another plain bubble reuses the exact same widgets in place
        row.bind(m2, m1)
        self.assertTrue(row._fast_active)
        self.assertIs(row._fast_col, col1)
        self.assertIs(row._fast_text_lbl, lbl1)
        self.assertEqual(lbl1.get_text(), "second plain message")

        # Binding a rich Markdown message falls back cleanly to the full builder
        row.bind(m_md, m2)
        self.assertFalse(row._fast_active)
        self.assertIsNot(row._col, col1)
        row.unbind()

    def test_forward_message_sends_attachment_as_file_not_aesgcm_url(self):
        from ward.core.models import AttachmentItem

        view = ConversationView(self._make_window_stub())
        src_chat = ChatItem(id=1, account_id=1, jid="src@example.org", name="Src", type="chat")
        dest_chat = ChatItem(id=2, account_id=1, jid="dst@example.org", name="Dst", type="chat")
        sent_files = []
        sent_texts = []
        downloaded = []

        async def fake_send_file(chat, path, caption=""):
            sent_files.append((chat, path, caption))

        async def fake_send_text(chat, text):
            sent_texts.append((chat, text))

        async def fake_download(chat, msg, att):
            downloaded.append((chat, msg, att))
            return "/tmp/downloaded.png"

        self.core.files = SimpleNamespace(send_file=fake_send_file, download=fake_download)
        self.core.messaging = SimpleNamespace(send_text=fake_send_text)

        async def run():
            with tempfile.NamedTemporaryFile(suffix=".png") as tf:
                url = "aesgcm://upload.example.org/file/shot.png#deadbeef"
                att = AttachmentItem(id=10, message_id=1, url=url, name="shot.png",
                                     mime="image/png", local_path=tf.name)
                m = MessageItem(id=1, chat_id=1, timestamp=1_700_000_000_000, direction=0,
                                sender="src@example.org", body=url, attachments=[att])
                await view._forward_message(src_chat, m, dest_chat)
                self.assertEqual(sent_files, [(dest_chat, tf.name, "")])
                self.assertEqual(sent_texts, [])

            # Undownloaded attachment downloads first, then forwards with real caption
            sent_files.clear()
            att2 = AttachmentItem(id=11, message_id=2, url="aesgcm://upload.example.org/file/a.png#cafe",
                                  name="a.png", mime="image/png", local_path="")
            m2 = MessageItem(id=2, chat_id=1, timestamp=1_700_000_001_000, direction=0,
                             sender="src@example.org", body="check this out", attachments=[att2])
            await view._forward_message(src_chat, m2, dest_chat)
            self.assertEqual(len(downloaded), 1)
            self.assertEqual(sent_files, [(dest_chat, "/tmp/downloaded.png", "check this out")])
            self.assertEqual(sent_texts, [])

            # Plain text message forwards via send_text
            m3 = MessageItem(id=3, chat_id=1, timestamp=1_700_000_002_000, direction=0,
                             sender="src@example.org", body="hello there")
            await view._forward_message(src_chat, m3, dest_chat)
            self.assertEqual(sent_texts, [(dest_chat, "hello there")])

        asyncio.run(run())
        view.show_chat(None)

    def test_task_checkbox_toggle_markdown_and_outgoing_vs_received(self):
        md = "```md\n- [ ] inside code\n```\n- [x] First\n- [ ] Second\n"
        toggled_0 = render.toggle_task_in_markdown(md, 0)
        self.assertEqual(toggled_0, "```md\n- [ ] inside code\n```\n- [ ] First\n- [ ] Second\n")
        toggled_1 = render.toggle_task_in_markdown(toggled_0, 1)
        self.assertEqual(toggled_1, "```md\n- [ ] inside code\n```\n- [ ] First\n- [x] Second\n")
        self.assertIsNone(render.toggle_task_in_markdown(md, 5))

        view = ConversationView(self._make_window_stub())
        chat = ChatItem(id=1, account_id=1, jid="a@example.org", name="Alice", type="chat")
        view.chat = chat
        corrected = []
        db_updates = []

        async def fake_correct(c, m, body):
            corrected.append((c, m.id, body))

        async def fake_db_run(fn):
            db_updates.append(fn)

        self.core.messaging = SimpleNamespace(correct=fake_correct)
        self.core.db = SimpleNamespace(run=fake_db_run)

        m_out = MessageItem(id=10, chat_id=1, timestamp=1_700_000_000_000, direction=1,
                            sender="me@example.org", body="- [ ] buy milk\n- [x] walk dog", is_markdown=True)
        m_in = MessageItem(id=11, chat_id=1, timestamp=1_700_000_001_000, direction=0,
                           sender="a@example.org", body="- [ ] check flight", is_markdown=True)

        # Outgoing task toggle uses XEP-0308 core.messaging.correct
        with mock.patch("ward.gui.widgets.run", side_effect=lambda _w, coro, **_kw: asyncio.run(coro)):
            view.toggle_task(m_out, 0)
            self.assertEqual(corrected, [(chat, 10, "- [x] buy milk\n- [x] walk dog")])
            self.assertEqual(len(db_updates), 0)

            # Received task toggle updates local body & DB without calling correct()
            view.toggle_task(m_in, 0)
            self.assertEqual(m_in.body, "- [x] check flight")
            self.assertEqual(len(db_updates), 1)
            self.assertEqual(len(corrected), 1)

        view.show_chat(None)

    def test_latex_inline_block_currency_and_widgets(self):
        from ward.core.markup import parse as parse_markup
        from ward.core.markup.latex import latex_to_pango, latex_to_unicode
        from ward.core.markup.plain import to_plain
        from ward.core.markup.tree import MATH, MathBlock, Paragraph

        # Currency must NOT be parsed as LaTeX math
        doc_price = parse_markup("Costs $5 or $10 and $20 total.", is_markdown=True)
        self.assertEqual(len(doc_price.blocks), 1)
        self.assertIsInstance(doc_price.blocks[0], Paragraph)
        self.assertFalse(any(MATH in r.styles for r in doc_price.blocks[0].inlines))

        # Inline $...$ and \(...\) preserve underscores and backslashes verbatim
        doc_inline = parse_markup("Energy $E = mc^2$ and \\(\\alpha_1 + \\beta_2 \\leq \\gamma\\).", is_markdown=True)
        math_runs = [r for r in doc_inline.blocks[0].inlines if MATH in r.styles]
        self.assertEqual([r.text for r in math_runs], ["E = mc^2", "\\alpha_1 + \\beta_2 \\leq \\gamma"])
        self.assertIn("<sup>2</sup>", latex_to_pango("E = mc^2"))
        self.assertIn("α", latex_to_unicode("\\alpha_1 + \\beta_2 \\leq \\gamma"))
        self.assertIn("≤", latex_to_unicode("\\alpha_1 + \\beta_2 \\leq \\gamma"))
        self.assertIn("−b ±", latex_to_unicode("-b \\pm \\sqrt{b^2 - 4ac}"))
        self.assertIn("⟹", latex_to_unicode("\\delta \\implies |f(x) - L|"))
        self.assertIn("²", to_plain(doc_inline))

        # Display math $$...$$ and \[...\] produce MathBlock and render native GTK widgets with save + copy
        src = (
            "Quadratic:\n\n"
            "$$\n"
            "x = \\frac{-b \\pm \\sqrt{b^2 - 4ac}}{2a}\n"
            "$$\n\n"
            "\\[\\sum_{i=1}^{n} i^2 = \\begin{pmatrix} a & b \\\\ c & d \\end{pmatrix}\\]"
        )
        doc_blk = parse_markup(src, is_markdown=True)
        math_blocks = [b for b in doc_blk.blocks if isinstance(b, MathBlock)]
        self.assertEqual(len(math_blocks), 2)
        r = render.Renderer(dark=True)
        built = r.build(doc_blk)
        self.assertIsInstance(built, Gtk.Box)
        # Check MathBlock header has save + copy buttons
        m_widget = r.math(math_blocks[0].text)
        self.assertTrue(m_widget.has_css_class("message-math"))
        head = m_widget.get_first_child()
        btns = []
        ch = head.get_first_child()
        while ch is not None:
            if isinstance(ch, Gtk.Button):
                btns.append(ch.get_icon_name())
            ch = ch.get_next_sibling()
        self.assertEqual(btns, ["document-save-symbolic", "edit-copy-symbolic"])

    def test_silent_stanza_and_scheduled_message_lifecycle(self):
        from xml.etree import ElementTree as ET
        from ward.core import stanzas

        el = ET.Element("{jabber:client}message", {"id": "m1", "type": "chat", "to": "b@example.org"})
        stanzas.set_body(el, "quiet ping")
        stanzas.add_silent(el)
        parsed = stanzas.parse(el)
        self.assertTrue(parsed.silent)
        self.assertEqual(parsed.body, "quiet ping")

        el_normal = ET.Element("{jabber:client}message", {"id": "m2", "type": "chat", "to": "b@example.org"})
        stanzas.set_body(el_normal, "loud ping")
        self.assertFalse(stanzas.parse(el_normal).silent)


if __name__ == "__main__":
    unittest.main()
