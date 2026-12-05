"""The message composer: a growing text box with Markdown shortcuts, emoji and nickname completion, reply and
edit banners, attachments (button, paste, drag and drop), typing notifications, drafts and a few /commands."""

from __future__ import annotations

import logging
import mimetypes
import os
import re
import tempfile

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from .. import deps, paths
from ..core.markup import emoji
from ..core.models import ChatItem, MessageItem
from ..i18n import _, ngettext
from . import compat, lifetime, widgets

log = logging.getLogger("ward.gui")

TYPING_PAUSE_MS = 5000
MAX_HEIGHT = 200
WORD_RE = re.compile(r"(?:^|\s)([:@][^\s:@]{1,40})$")
COMMANDS = {
    "me": "",
    "nick": "groupchat",
    "topic": "groupchat",
    "invite": "groupchat",
    "kick": "groupchat",
    "ban": "groupchat",
    "part": "groupchat",
}


def _spelling(view: Gtk.TextView, languages: list[str]) -> object | None:
    """libspelling, when installed: red underlines and suggestions in the context menu."""
    try:
        import gi

        gi.require_version("Spelling", "1")
        gi.require_version("GtkSource", "5")
        from gi.repository import Spelling
    except (ImportError, ValueError):
        return None
    try:
        checker = Spelling.Checker.get_default()
        if languages:
            checker.set_language(languages[0])
        adapter = Spelling.TextBufferAdapter.new(view.get_buffer(), checker)
        view.set_extra_menu(adapter.get_menu_model())
        view.insert_action_group("spelling", adapter)
        adapter.set_enabled(True)
        return adapter
    except Exception:
        return None


def _make_view() -> Gtk.TextView:
    try:
        import gi

        gi.require_version("GtkSource", "5")
        from gi.repository import GtkSource

        buf = GtkSource.Buffer()
        buf.set_highlight_syntax(False)

        def follow_style(*_a) -> None:     # the default scheme is the light one: dark text on a dark window
            name = "Adwaita-dark" if Adw.StyleManager.get_default().get_dark() else "Adwaita"
            scheme = GtkSource.StyleSchemeManager.get_default().get_scheme(name)
            if scheme is not None:
                buf.set_style_scheme(scheme)
        follow_style()
        lifetime.watch(Adw.StyleManager.get_default(), "notify::dark", follow_style)
        return GtkSource.View(buffer=buf, wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False)
    except (ImportError, ValueError):
        return Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False)


class Composer(Gtk.Box):
    __gtype_name__ = "WardComposer"

    def __init__(self, view):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4, css_classes=["composer"])
        self.view = view
        self.core = view.core
        self.settings = view.settings
        self.chat: ChatItem | None = None
        self.reply_to: MessageItem | None = None
        self.editing: MessageItem | None = None
        self._loading = False
        self._pause_timer = 0
        self._last_typed_us = 0
        self._fit_idle = 0
        self._focus_idle = 0
        self._spell_idle = 0
        self._last_fit: tuple[int, bool] | None = None
        self._last_empty: bool | None = None
        self._last_placeholder = ""
        self._completions: list[tuple[str, str]] = []
        self._completion_word = ""

        # reply / edit banner
        self.banner = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_UP)
        bbox = Gtk.Box(spacing=8, css_classes=["composer-banner"])
        self.banner_icon = Gtk.Image()
        bbox.append(self.banner_icon)
        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        self.banner_title = Gtk.Label(xalign=0, css_classes=["heading"], ellipsize=Pango.EllipsizeMode.END)
        self.banner_text = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, css_classes=["dim-label"])
        texts.append(self.banner_title)
        texts.append(self.banner_text)
        bbox.append(texts)
        close = Gtk.Button(icon_name="window-close-symbolic", css_classes=["flat", "circular"],
                           valign=Gtk.Align.CENTER, tooltip_text=_("Cancel (Escape)"))
        close.connect("clicked", lambda *_: self.cancel())
        bbox.append(close)
        self.banner.set_child(bbox)
        self.append(self.banner)

        # formatting toolbar (optional)
        self.toolbar = Gtk.Box(spacing=2, margin_start=8, visible=self.settings["chats.toolbar"])
        for icon, tip, before, after in (("format-text-bold-symbolic", _("Bold (Ctrl+B)"), "**", "**"),
                                         ("format-text-italic-symbolic", _("Italic (Ctrl+I)"), "_", "_"),
                                         ("format-text-strikethrough-symbolic", _("Strikethrough"), "~~", "~~"),
                                         ("ward-markdown-symbolic", _("Code"), "`", "`"),
                                         ("format-indent-more-symbolic", _("Quote"), "> ", "")):
            b = Gtk.Button(icon_name=icon, tooltip_text=tip, css_classes=["flat"])
            b.connect("clicked", lambda _b, x=before, y=after: self.wrap_selection(x, y))
            self.toolbar.append(b)
        self.append(self.toolbar)

        row = Gtk.Box(spacing=6)
        self.append(row)
        self.attach_button = Gtk.Button(icon_name="ward-attach-symbolic", css_classes=["flat", "circular"],
                                        valign=Gtk.Align.CENTER, tooltip_text=_("Send a file"))
        self.attach_button.connect("clicked", lambda *_: self.choose_files())
        row.append(self.attach_button)

        box = Gtk.Box(css_classes=["composer-box"], hexpand=True)
        row.append(box)
        overlay = Gtk.Overlay(hexpand=True)
        self.text = _make_view()
        self.text.set_top_margin(6)
        self.text.set_bottom_margin(6)
        self.text.set_left_margin(4)
        self.text.set_right_margin(4)
        self.text.set_hexpand(True)
        self.buffer = self.text.get_buffer()
        if hasattr(self.buffer, "set_enable_undo"):
            self.buffer.set_enable_undo(True)
        # a scrolled window's vertical scrollbar would make the box two lines high while empty: grow with the
        # text instead (_fit), and only show a scrollbar beyond MAX_HEIGHT
        self.scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                           vscrollbar_policy=Gtk.PolicyType.EXTERNAL)
        self.scroller.set_child(self.text)
        overlay.set_child(self.scroller)
        self.placeholder = Gtk.Label(xalign=0, css_classes=["dim-label"], can_target=False, margin_start=4,
                                     margin_top=6, valign=Gtk.Align.START, ellipsize=Pango.EllipsizeMode.END)
        overlay.add_overlay(self.placeholder)
        box.append(overlay)
        self.emoji_button = Gtk.MenuButton(icon_name="ward-emoji-symbolic", css_classes=["flat", "circular"],
                                           valign=Gtk.Align.CENTER, tooltip_text=_("Emoji"))
        widgets.emoji_button(self.emoji_button, self.settings, self._insert)
        box.append(self.emoji_button)
        self.send_button = Gtk.Button(icon_name="ward-send-symbolic", css_classes=["suggested-action", "circular", "send-button"],
                                      valign=Gtk.Align.CENTER, sensitive=False,
                                      tooltip_text=_("Send (right-click or Ctrl+Shift+Enter for options)"))
        self.send_button.connect("clicked", lambda *_: self.send())
        send_rc = Gtk.GestureClick(button=3)
        send_rc.connect("pressed", lambda *_: self._show_send_menu())
        self.send_button.add_controller(send_rc)
        self._send_menu_popover: Gtk.Popover | None = None
        row.append(self.send_button)

        self.buffer.connect("changed", self._on_changed)
        # Right-clicking a word has to put the cursor on it: libspelling builds its suggestions from
        # the word at the cursor and drops a correction while a selection exists, which is why
        # picking a suggestion after highlighting the word did nothing.
        right_click = Gtk.GestureClick(button=3)
        right_click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        right_click.connect("pressed", self._on_right_click)
        self.text.add_controller(right_click)
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_key)
        self.text.add_controller(keys)
        self.text.connect("paste-clipboard", self._on_paste)
        focus = Gtk.EventControllerFocus()
        focus.connect("leave", lambda *_: self._set_state("paused") if self.buffer.get_char_count() > 0 else None)
        self.text.add_controller(focus)

        self.popover = Gtk.Popover(autohide=False, has_arrow=False, position=Gtk.PositionType.TOP)
        self.popover.set_parent(self.text)
        self.popover_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE, css_classes=["navigation-sidebar"])
        self.popover_list.connect("row-activated", lambda _l, r: self._complete(r.get_index()))
        self.popover.set_child(self.popover_list)
        # GtkTextView cannot remove a popover attached with set_parent and loops forever trying: detach it when
        # the composer goes, before the text view is disposed
        popover = self.popover
        lifetime.when_unrooted(self, lambda: (self._cancel_timers(),
                                              popover.get_parent() is not None and popover.unparent()))

        # the spell checker loads its dictionaries: only once someone starts writing
        self._spell = None
        spell_focus = Gtk.EventControllerFocus()

        def first_focus(*_a) -> None:
            if spell_focus.get_widget() is None:
                return
            # not while GTK is still delivering this event to it
            if not self._spell_idle:
                self._spell_idle = GLib.idle_add(self._remove_spell_focus, spell_focus)
            if self.settings["chats.spellcheck"] and deps.have("spelling") and self._spell is None:
                self._spell = _spelling(self.text, self.settings["chats.spell_languages"])
        spell_focus.connect("enter", first_focus)
        self.text.add_controller(spell_focus)
        lifetime.watch(self.settings, "changed::chats.toolbar", lambda *_: self.toolbar.set_visible(
            self.settings["chats.toolbar"]))
        self._update_placeholder(force=True)
        hadj = self.scroller.get_hadjustment()
        if hadj is not None:
            hadj.connect("notify::page-size", lambda *_: self._queue_fit())
        self.text.connect("map", lambda *_: self._queue_fit())

    def _cancel_timers(self) -> None:
        for attr in ("_pause_timer", "_fit_idle", "_focus_idle", "_spell_idle"):
            sid = getattr(self, attr, 0)
            if sid:
                GLib.source_remove(sid)
                setattr(self, attr, 0)

    def _remove_spell_focus(self, ctrl) -> bool:
        self._spell_idle = 0
        if hasattr(self, "text") and ctrl.get_widget() is not None:
            self.text.remove_controller(ctrl)
        return False

    # ================================================================== chat switching
    def set_chat(self, chat: ChatItem | None) -> None:
        if self._pause_timer:
            GLib.source_remove(self._pause_timer)
            self._pause_timer = 0
        if self._focus_idle:
            GLib.source_remove(self._focus_idle)
            self._focus_idle = 0
        self.cancel(clear=False)
        self.chat = chat
        if chat is None:
            self.set_encryption_class("enc-omemo")
        self._loading = True
        self.buffer.set_text(chat.draft if chat is not None else "")
        self._loading = False
        self._update_placeholder(force=True)
        self.set_sensitive(chat is not None)
        if chat is not None:
            self._focus_idle = GLib.idle_add(self.grab_focus_text)

    def save_draft(self) -> None:
        if self.chat is not None and self.editing is None:
            self.core.chats.set_draft(self.chat, self._text())

    def set_encryption_class(self, enc_cls: str) -> None:
        for c in ("enc-plain", "enc-omemo", "enc-pq"):
            self.send_button.remove_css_class(c)
        if enc_cls in ("enc-plain", "enc-omemo", "enc-pq"):
            self.send_button.add_css_class(enc_cls)

    def grab_focus_text(self) -> bool:
        self._focus_idle = 0
        if hasattr(self, "text") and self.chat is not None and self.get_root() is not None:
            self.text.grab_focus()
        return False

    def _text(self) -> str:
        return self.buffer.get_text(self.buffer.get_start_iter(), self.buffer.get_end_iter(), False)

    def _update_placeholder(self, force: bool = False) -> None:
        chat = self.chat
        empty = self.buffer.get_char_count() == 0
        if force or empty != self._last_empty:
            self._last_empty = empty
            self.placeholder.set_visible(empty)
            self.send_button.set_sensitive(not empty)
        if chat is None or not (force or empty):
            return
        state = chat.encryption_state
        if self.editing is not None:
            text = _("Edit message")
        elif state in ("pq", "omemo", "omemo-legacy", "pgp"):
            text = _("Encrypted message")
        elif chat.type == "groupchat":
            text = _("Message %s") % (chat.name or chat.jid)
        else:
            text = _("Message")
        if text != self._last_placeholder:
            self._last_placeholder = text
            self.placeholder.set_text(text)

    # ================================================================== typing
    def _queue_fit(self) -> None:
        if hasattr(self, "_fit_idle") and not self._fit_idle:
            self._fit_idle = GLib.idle_add(self._fit)

    def _fit(self) -> bool:
        if not hasattr(self, "scroller"):
            return False
        self._fit_idle = 0
        width = self.scroller.get_width()
        if width <= 0:
            return False
        natural = self.text.measure(Gtk.Orientation.VERTICAL, width)[1]
        height = max(1, min(natural, MAX_HEIGHT))
        overflow = natural > MAX_HEIGHT
        fit_key = (height, overflow)
        if fit_key == self._last_fit:
            return False
        self._last_fit = fit_key
        self.scroller.set_min_content_height(height)
        self.scroller.set_max_content_height(MAX_HEIGHT)
        self.scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC if overflow
                                 else Gtk.PolicyType.EXTERNAL)
        return False

    def _on_right_click(self, _gesture, _n_press: int, x: float, y: float) -> None:
        """Put the cursor on the word under the pointer before the menu opens.

        libspelling lists corrections for the word at the cursor and refuses to replace
        anything while a selection exists, so a right-click on a highlighted word showed
        suggestions that did nothing when picked.
        """
        ok, it = self.text.get_iter_at_location(x, y)
        if not ok:
            return
        begin = it.copy()
        if not begin.starts_word():
            if not begin.inside_word():
                return
            begin.backward_word_start()
        end = it.copy()
        if not end.ends_word():
            end.forward_word_end()
        if begin.equal(end):
            return
        self.buffer.place_cursor(begin)     # also clears the selection
        if self._spell is not None:
            # refresh at once rather than after the 100ms cursor timeout, so the popup opens with
            # corrections for the word that was clicked
            self._spell.update_corrections()

    def _on_changed(self, _buf) -> None:
        self._queue_fit()
        self._update_placeholder()
        if self._loading or self.chat is None:
            return
        text = "" if self.buffer.get_char_count() == 0 else self._text()
        if self.editing is None:
            self.core.chats.set_draft(self.chat, text)
        self._set_state("composing" if text else "active")
        if text:
            self._last_typed_us = GLib.get_monotonic_time()
            if not self._pause_timer:
                self._pause_timer = GLib.timeout_add(TYPING_PAUSE_MS, self._paused)
        elif self._pause_timer:
            GLib.source_remove(self._pause_timer)
            self._pause_timer = 0
        self._update_completion()

    def _paused(self) -> bool:
        self._pause_timer = 0
        if not hasattr(self, "chat") or self.chat is None or self.buffer.get_char_count() == 0:
            return False
        elapsed_ms = (GLib.get_monotonic_time() - self._last_typed_us) // 1000
        remaining_ms = TYPING_PAUSE_MS - elapsed_ms
        if remaining_ms > 50:
            self._pause_timer = GLib.timeout_add(int(remaining_ms), self._paused)
            return False
        self._set_state("paused")
        return False

    def _set_state(self, state: str) -> None:
        if self.chat is not None:
            try:
                self.core.messaging.set_chat_state(self.chat, state)
            except Exception:
                pass

    # ================================================================== keys
    def _on_key(self, _ctrl, keyval: int, _code: int, state: Gdk.ModifierType) -> bool:
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        if self.popover.get_visible():
            if keyval in (Gdk.KEY_Down, Gdk.KEY_Up):
                self._move_completion(1 if keyval == Gdk.KEY_Down else -1)
                return True
            if keyval in (Gdk.KEY_Tab, Gdk.KEY_Return, Gdk.KEY_KP_Enter):
                row = self.popover_list.get_selected_row()
                self._complete(row.get_index() if row else 0)
                return True
            if keyval == Gdk.KEY_Escape:
                self.popover.popdown()
                return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            if ctrl and shift:
                self._show_send_menu()
                return True
            send_with_ctrl = self.settings["chats.send_with"] == "ctrl_enter"
            if shift or (ctrl != send_with_ctrl):
                if send_with_ctrl and not ctrl:
                    return False
                self.buffer.insert_at_cursor("\n")
                return True
            self.send()
            return True
        if keyval == Gdk.KEY_Escape:
            if self.reply_to is not None or self.editing is not None:
                self.cancel()
                return True
            return False
        if keyval in (Gdk.KEY_Page_Up, Gdk.KEY_Page_Down) and not ctrl:
            self._scroll_messages(-1 if keyval == Gdk.KEY_Page_Up else 1)
            return True
        if keyval == Gdk.KEY_Up and self.buffer.get_char_count() == 0 and not ctrl:
            last = self._last_own_message()
            if last is not None:
                self.start_edit(last)
                return True
        if ctrl and keyval in (Gdk.KEY_b, Gdk.KEY_B):
            self.wrap_selection("**", "**")
            return True
        if ctrl and keyval in (Gdk.KEY_i, Gdk.KEY_I):
            self.wrap_selection("_", "_")
            return True
        if keyval == Gdk.KEY_Tab and not ctrl and self.chat is not None and self.chat.type == "groupchat":
            return self._tab_nick()
        return False

    def edit_last(self) -> None:
        last = self._last_own_message()
        if last is not None:
            self.start_edit(last)

    def _scroll_messages(self, pages: float) -> None:
        adj = self.view.vadj
        adj.set_value(max(0, min(adj.get_upper() - adj.get_page_size(),
                                 adj.get_value() + pages * adj.get_page_size() * 0.9)))

    def _last_own_message(self) -> MessageItem | None:
        ml = self.view.ml
        if ml is None:
            return None
        store = ml.store
        for i in range(store.get_n_items() - 1, -1, -1):
            m = store.get_item(i)
            if m.outgoing and not m.retracted and m.kind in ("text", "me") and m.body:
                return m
        return None

    def wrap_selection(self, before: str, after: str) -> None:
        b = self.buffer
        if b.get_has_selection():
            start, end = b.get_selection_bounds()
            text = b.get_text(start, end, False)
            b.begin_user_action()
            b.delete(start, end)
            b.insert(start, before + text + after)
            b.end_user_action()
        else:
            b.insert_at_cursor(before + after)
            it = b.get_iter_at_mark(b.get_insert())
            it.backward_chars(len(after))
            b.place_cursor(it)
        self.text.grab_focus()

    def _insert(self, text: str) -> None:
        self.buffer.insert_at_cursor(text)
        self.text.grab_focus()

    # ================================================================== completion
    def _word_before_cursor(self) -> str:
        it = self.buffer.get_iter_at_mark(self.buffer.get_insert())
        offset = it.get_line_offset()
        if offset == 0:
            return ""
        start = it.copy()
        if offset > 45:
            start.backward_chars(45)
        else:
            start.set_line_offset(0)
        m = WORD_RE.search(self.buffer.get_text(start, it, False))
        if not m:
            return ""
        if start.get_line_offset() > 0 and m.start() == 0 and m.start(1) == 0:
            return ""
        return m.group(1)

    def _update_completion(self) -> None:
        word = self._word_before_cursor()
        if not word:
            self._completions = []
            self._completion_word = ""
            if self.popover.get_visible():
                self.popover.popdown()
            return
        items: list[tuple[str, str]] = []
        if word.startswith(":") and len(word) >= 3 and self.settings["chats.shortcodes"]:
            items = [(e + "  :" + name + ":", e) for name, e in emoji.complete(word)]
        elif word.startswith("@") and self.chat is not None and self.chat.type == "groupchat":
            prefix = word[1:].lower()
            our_nick = self.chat.our_nick
            matches = [n for n in self.view.mention_names()
                       if n != our_nick and n.lower().startswith(prefix)]
            items = [(n, n) for n in sorted(matches, key=str.lower)[:8]]
        if not items:
            self._completions = []
            self._completion_word = word
            if self.popover.get_visible():
                self.popover.popdown()
            return
        if items != self._completions:
            self._completions = items
            widgets.clear(self.popover_list)
            for label, _v in items:
                self.popover_list.append(Gtk.Label(label=label, xalign=0, margin_start=6, margin_end=6))
            self.popover_list.select_row(self.popover_list.get_row_at_index(0))
        if not self.text.get_realized() or self.get_root() is None:
            self._completion_word = word
            return
        if word != self._completion_word or not self.popover.get_visible():
            self._completion_word = word
            it = self.buffer.get_iter_at_mark(self.buffer.get_insert())
            rect = self.text.get_iter_location(it)
            x, y = self.text.buffer_to_window_coords(Gtk.TextWindowType.WIDGET, rect.x, rect.y)
            r = Gdk.Rectangle()
            r.x, r.y, r.width, r.height = x, y, 1, rect.height
            self.popover.set_pointing_to(r)
        if not self.popover.get_visible():
            self.popover.popup()

    def _move_completion(self, delta: int) -> None:
        row = self.popover_list.get_selected_row()
        i = (row.get_index() if row else -1) + delta
        i = max(0, min(len(self._completions) - 1, i))
        self.popover_list.select_row(self.popover_list.get_row_at_index(i))

    def _complete(self, index: int) -> None:
        if not (0 <= index < len(self._completions)):
            return
        value = self._completions[index][1]
        word = self._completion_word
        it = self.buffer.get_iter_at_mark(self.buffer.get_insert())
        start = it.copy()
        start.backward_chars(len(word))
        if word.startswith("@"):
            at_start = start.get_offset() == 0
            value = value + (": " if at_start else " ")
        self.buffer.begin_user_action()
        self.buffer.delete(start, it)
        self.buffer.insert(start, value)
        self.buffer.end_user_action()
        self.popover.popdown()

    def _tab_nick(self) -> bool:
        """IRC habit: Tab after the start of a nickname completes it."""
        it = self.buffer.get_iter_at_mark(self.buffer.get_insert())
        start = it.copy()
        start.set_line_offset(0)
        before = self.buffer.get_text(start, it, False)
        m = re.search(r"(\S+)$", before)
        if not m:
            return False
        prefix = m.group(1).lower()
        names = [n for n in self.view.mention_names() if n.lower().startswith(prefix)]
        if not names:
            return False
        name = min(names, key=str.lower)
        s = it.copy()
        s.backward_chars(len(m.group(1)))
        self.buffer.delete(s, it)
        self.buffer.insert(s, name + (": " if s.get_offset() == 0 else " "))
        return True

    # ================================================================== reply and edit
    def start_reply(self, m: MessageItem) -> None:
        self.editing = None
        self.reply_to = m
        self.banner_icon.set_from_icon_name("ward-reply-symbolic")
        self.banner_title.set_text(_("Reply to %s") % self.view.display_name(m))
        preview_src = m.body or (m.attachments[0].name if m.attachments else "")
        self.banner_text.set_text(preview_src.partition("\n")[0].rstrip("\r") if preview_src else "")
        self.banner.get_child().remove_css_class("editing")
        self.banner.set_reveal_child(True)
        self._update_placeholder(force=True)
        self.text.grab_focus()

    def start_edit(self, m: MessageItem) -> None:
        self.save_draft()
        self.reply_to = None
        self.editing = m
        self.banner_icon.set_from_icon_name("document-edit-symbolic")
        self.banner_title.set_text(_("Edit message"))
        self.banner_text.set_text(m.body.partition("\n")[0].rstrip("\r") if m.body else "")
        self.banner.get_child().add_css_class("editing")
        self.banner.set_reveal_child(True)
        self._loading = True
        self.buffer.set_text(m.body)
        self._loading = False
        self._update_placeholder(force=True)
        self.text.grab_focus()

    def quote(self, m: MessageItem) -> None:
        quoted = "\n".join("> " + line for line in m.body.splitlines()) + "\n"
        self.buffer.insert(self.buffer.get_start_iter(), quoted)
        self.text.grab_focus()

    def cancel(self, clear: bool = True) -> None:
        was_editing = self.editing is not None
        self.reply_to = None
        self.editing = None
        self.banner.set_reveal_child(False)
        if was_editing and clear:
            self._loading = True
            self.buffer.set_text(self.chat.draft if self.chat is not None else "")
            self._loading = False
        self._update_placeholder(force=True)

    # ================================================================== sending
    def send(self, silent: bool = False) -> None:
        chat = self.chat
        text = self._text()
        if chat is None or not text.strip():
            return
        if self.settings["chats.shortcodes"]:
            text = emoji.replace_shortcodes(text)
        if self.settings["chats.ascii_smileys"]:
            text = emoji.replace_smileys(text)
        if self.editing is not None:
            msg = self.editing
            self.cancel(clear=False)
            self._clear()
            widgets.run(self, self.core.messaging.correct(chat, msg, text), error=_("Could not edit"))
            return
        if text.startswith("/") and not text.startswith("//") and self._command(chat, text):
            self._clear()
            return
        if text.startswith("//"):
            text = text[1:]
        reply = self.reply_to
        self.cancel(clear=False)
        self._clear()
        widgets.run(self, self.core.messaging.send_text(chat, text, reply, silent=silent), error=_("Could not send"))
        self.view.scroll_to_bottom()

    def _show_send_menu(self) -> None:
        chat = self.chat
        if chat is None or not self._text().strip():
            return
        if self._send_menu_popover is not None:
            self._send_menu_popover.unparent()
        pop = Gtk.Popover()
        pop.set_parent(self.send_button)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                      margin_top=4, margin_bottom=4, margin_start=4, margin_end=4)

        def add_item(icon: str, label: str, cb) -> None:
            b = Gtk.Button(css_classes=["flat"])
            row = Gtk.Box(spacing=8)
            row.append(Gtk.Image.new_from_icon_name(icon))
            row.append(Gtk.Label(label=label, xalign=0))
            b.set_child(row)
            b.connect("clicked", lambda *_: (pop.popdown(), cb()))
            box.append(b)

        add_item("notifications-disabled-symbolic", _("Send silently"), lambda: self.send(silent=True))
        add_item("alarm-symbolic", _("Schedule send…"), self._show_schedule_dialog)
        pop.set_child(box)
        self._send_menu_popover = pop
        pop.popup()

    def _show_schedule_dialog(self) -> None:
        import datetime as _dt
        import time as _time

        chat = self.chat
        text = self._text()
        if chat is None or not text.strip():
            return
        if self.settings["chats.shortcodes"]:
            text = emoji.replace_shortcodes(text)
        if self.settings["chats.ascii_smileys"]:
            text = emoji.replace_smileys(text)
        reply = self.reply_to

        dlg = compat.Dialog(_("Schedule message"), 360, 320)
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                       margin_top=12, margin_bottom=16, margin_start=16, margin_end=16)

        silent_row = Adw.SwitchRow(title=_("Send silently"), subtitle=_("Deliver without notification sound"))
        opts_group = Adw.PreferencesGroup()
        opts_group.add(silent_row)
        body.append(opts_group)

        def commit(send_at_ms: int, label: str) -> None:
            self.core.messaging.schedule_message(chat, text, send_at_ms, reply_to=reply,
                                                 silent=silent_row.get_active())
            self.cancel(clear=False)
            self._clear()
            dlg.close()
            compat.toast(self, _("Scheduled: %s") % label)

        now_s = _time.time()
        tomorrow_9 = _dt.datetime.now().replace(hour=9, minute=0, second=0, microsecond=0) + _dt.timedelta(days=1)
        presets = [
            (_("In 15 minutes"), int((now_s + 15 * 60) * 1000)),
            (_("In 1 hour"), int((now_s + 60 * 60) * 1000)),
            (_("In 3 hours"), int((now_s + 3 * 60 * 60) * 1000)),
            (_("Tomorrow at 9:00 AM"), int(tomorrow_9.timestamp() * 1000)),
        ]
        pbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        for label, ts in presets:
            btn = Gtk.Button(label=label, css_classes=["pill"])
            btn.connect("clicked", lambda _b, t=ts, lb=label: commit(t, lb))
            pbox.append(btn)
        body.append(pbox)

        custom_row = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER, margin_top=4)
        hrs = Gtk.SpinButton.new_with_range(0, 168, 1)
        hrs.set_value(0)
        mins = Gtk.SpinButton.new_with_range(1, 59, 5)
        mins.set_value(30)
        custom_row.append(Gtk.Label(label=_("In")))
        custom_row.append(hrs)
        custom_row.append(Gtk.Label(label=_("h")))
        custom_row.append(mins)
        custom_row.append(Gtk.Label(label=_("m")))
        custom_btn = Gtk.Button(label=_("Schedule"), css_classes=["suggested-action"])

        def do_custom(*_a) -> None:
            delta_s = int(hrs.get_value()) * 3600 + int(mins.get_value()) * 60
            if delta_s <= 0:
                return
            ts = int((_time.time() + delta_s) * 1000)
            commit(ts, _dt.datetime.fromtimestamp(ts / 1000).strftime("%b %d, %H:%M"))

        custom_btn.connect("clicked", do_custom)
        custom_row.append(custom_btn)
        body.append(custom_row)

        tv.set_content(body)
        dlg.set_child(tv)
        dlg.present(self.get_root())

    def edit_scheduled_dialog(self, item: dict) -> None:
        import datetime as _dt
        import time as _time

        item_id = item["id"]
        selected_ts = [int(item.get("send_at", 0))]

        dlg = compat.Dialog(_("Edit scheduled message"), 400, 420)
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        tv.add_top_bar(hb)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                       margin_top=12, margin_bottom=16, margin_start=16, margin_end=16)

        # Editable message text
        sc = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, min_content_height=80, max_content_height=140)
        tv_edit = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=8, bottom_margin=8,
                               left_margin=8, right_margin=8, css_classes=["card"])
        tv_edit.get_buffer().set_text(item.get("text", ""))
        sc.set_child(tv_edit)
        body.append(sc)

        when_lbl = Gtk.Label(
            label=_("Scheduled for %s") % _dt.datetime.fromtimestamp(selected_ts[0] / 1000).strftime("%b %d, %H:%M"),
            xalign=0, css_classes=["caption", "dim-label"],
        )
        body.append(when_lbl)

        def set_when(ts_ms: int) -> None:
            selected_ts[0] = ts_ms
            when_lbl.set_text(_("Scheduled for %s") % _dt.datetime.fromtimestamp(ts_ms / 1000).strftime("%b %d, %H:%M"))

        now_s = _time.time()
        tomorrow_9 = _dt.datetime.now().replace(hour=9, minute=0, second=0, microsecond=0) + _dt.timedelta(days=1)
        presets = [
            (_("+15m"), int((now_s + 15 * 60) * 1000)),
            (_("+1h"), int((now_s + 60 * 60) * 1000)),
            (_("+3h"), int((now_s + 3 * 60 * 60) * 1000)),
            (_("Tomorrow 9:00"), int(tomorrow_9.timestamp() * 1000)),
        ]
        prow = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER)
        for label, ts in presets:
            b = Gtk.Button(label=label, css_classes=["pill"])
            b.connect("clicked", lambda _b, t=ts: set_when(t))
            prow.append(b)
        body.append(prow)

        custom_row = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER)
        hrs = Gtk.SpinButton.new_with_range(0, 168, 1)
        hrs.set_value(0)
        mins = Gtk.SpinButton.new_with_range(1, 59, 5)
        mins.set_value(30)
        custom_row.append(Gtk.Label(label=_("In")))
        custom_row.append(hrs)
        custom_row.append(Gtk.Label(label=_("h")))
        custom_row.append(mins)
        custom_row.append(Gtk.Label(label=_("m")))
        apply_t = Gtk.Button(label=_("Set time"))
        apply_t.connect("clicked", lambda *_: set_when(
            int((_time.time() + int(hrs.get_value()) * 3600 + int(mins.get_value()) * 60) * 1000)
        ))
        custom_row.append(apply_t)
        body.append(custom_row)

        silent_row = Adw.SwitchRow(title=_("Send silently"), active=bool(item.get("silent")))
        grp = Adw.PreferencesGroup()
        grp.add(silent_row)
        body.append(grp)

        actions = Gtk.Box(spacing=8, halign=Gtk.Align.END, margin_top=4)
        del_btn = Gtk.Button(label=_("Delete"), css_classes=["destructive-action"])
        del_btn.connect("clicked", lambda *_: (self.core.messaging.cancel_scheduled(item_id), dlg.close()))
        now_btn = Gtk.Button(label=_("Send now"))

        def do_send_now(*_a) -> None:
            buf = tv_edit.get_buffer()
            txt = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            if txt.strip():
                self.core.messaging.update_scheduled(item_id, text=txt, silent=silent_row.get_active())
            dlg.close()
            widgets.run(self, self.core.messaging.send_scheduled_now(item_id))

        now_btn.connect("clicked", do_send_now)
        save_btn = Gtk.Button(label=_("Save"), css_classes=["suggested-action"])

        def do_save(*_a) -> None:
            buf = tv_edit.get_buffer()
            txt = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            if txt.strip():
                self.core.messaging.update_scheduled(item_id, text=txt, send_at_ms=selected_ts[0],
                                                     silent=silent_row.get_active())
            dlg.close()

        save_btn.connect("clicked", do_save)
        actions.append(del_btn)
        actions.append(now_btn)
        actions.append(save_btn)
        body.append(actions)

        tv.set_content(body)
        dlg.set_child(tv)
        dlg.present(self.get_root())

    def _clear(self) -> None:
        self._loading = True
        self.buffer.set_text("")
        self._loading = False
        self._update_placeholder(force=True)
        self._completions = []
        self._completion_word = ""
        if self.popover.get_visible():
            self.popover.popdown()
        if self._pause_timer:
            GLib.source_remove(self._pause_timer)
            self._pause_timer = 0
        if self.chat is not None:
            self.core.chats.set_draft(self.chat, "")

    def _command(self, chat: ChatItem, text: str) -> bool:
        """Group commands; returns False to send the text as a message (/me, unknown commands)."""
        name, _sp, arg = text[1:].partition(" ")
        name = name.lower()
        arg = arg.strip()
        if name not in COMMANDS or not COMMANDS[name]:
            return False
        if COMMANDS[name] == "groupchat" and chat.type != "groupchat":
            compat.toast(self, _("/%s only works in groups") % name)
            return True
        muc = self.core.muc
        if name == "nick" and arg:
            widgets.run(self, muc.change_nick(chat, arg))
        elif name == "topic":
            widgets.run(self, muc.set_subject(chat, arg), error=_("Could not change the topic"))
        elif name == "invite" and arg:
            widgets.run(self, muc.invite(chat, arg.split()[0], " ".join(arg.split()[1:])),
                        done=lambda _r: compat.toast(self, _("Invited %s") % arg.split()[0]))
        elif name == "kick" and arg:
            nick, _s, reason = arg.partition(" ")
            widgets.run(self, muc.kick(chat, nick, reason), error=_("Could not remove %s") % nick)
        elif name == "ban" and arg:
            jid, _s, reason = arg.partition(" ")
            widgets.run(self, muc.ban(chat, jid, reason), error=_("Could not ban %s") % jid)
        elif name == "part":
            widgets.run(self, muc.leave(chat, arg))
            self.view.window.show_chat(None)
        else:
            compat.toast(self, _("Usage: /%s …") % name)
        return True

    # ================================================================== files
    def choose_files(self) -> None:
        dialog = Gtk.FileDialog(title=_("Send files"), modal=True)

        def done(d, res):
            try:
                files = d.open_multiple_finish(res)
            except GLib.Error:
                return
            paths_ = [files.get_item(i).get_path() for i in range(files.get_n_items())]
            self.send_files([p for p in paths_ if p])
        dialog.open_multiple(self.get_root(), None, done)

    def send_files(self, file_paths: list[str]) -> None:
        chat = self.chat
        if chat is None:
            return
        caption = ""
        for p in file_paths:
            widgets.run(self, self.core.files.send_file(chat, p, caption), error=_("Could not send %s") %
                        os.path.basename(p))
        self.view.scroll_to_bottom()

    def _on_paste(self, view) -> None:
        clip = view.get_clipboard()
        formats = clip.get_formats()
        if formats.contain_gtype(Gdk.FileList):
            # files copied in a file manager: send them, rather than pasting their file:// addresses as text
            view.stop_emission_by_name("paste-clipboard")

            def got_files(c, res):
                try:
                    value = c.read_value_finish(res)
                except GLib.Error as e:
                    log.info("could not read the files on the clipboard: %s", e.message)
                    return
                files = value.get_files() if hasattr(value, "get_files") else []
                self.confirm_files([f.get_path() for f in files if f.get_path()])
            clip.read_value_async(Gdk.FileList, GLib.PRIORITY_DEFAULT, None, got_files)
            return
        if formats.contain_gtype(Gdk.Texture) and not formats.contain_mime_type("text/plain"):
            view.stop_emission_by_name("paste-clipboard")

            def got(c, res):
                try:
                    tex = c.read_texture_finish(res)
                except GLib.Error:
                    return
                if tex is None:
                    return
                folder = paths.ensure(os.path.join(paths.files_cache(), "pasted"))
                fd, path = tempfile.mkstemp(prefix="pasted-", suffix=".png", dir=folder)
                os.close(fd)
                tex.save_to_png(path)
                self._confirm_image(path)
            clip.read_texture_async(None, got)

    def confirm_files(self, file_paths: list[str]) -> None:
        """Pasted files: ask first, so a paste into the wrong chat sends nothing."""
        file_paths = [p for p in file_paths if os.path.isfile(p)]
        if not file_paths:
            if self.chat is not None:
                compat.toast(self, _("Only files can be sent, not folders"))
            return
        if len(file_paths) == 1 and (mimetypes.guess_type(file_paths[0])[0] or "").startswith("image/"):
            self._confirm_image(file_paths[0], temporary=False)
            return
        names = "\n".join(os.path.basename(p) for p in file_paths[:8])
        if len(file_paths) > 8:
            names += "\n…"
        title = ngettext("Send this file?", "Send these %d files?", len(file_paths)) % len(file_paths) \
            if len(file_paths) > 1 else _("Send this file?")
        compat.alert(self, title, names, [("cancel", _("Cancel"), ""), ("send", _("Send"), "suggested")],
                     lambda r: self.send_files(file_paths) if r == "send" else None, default="send")

    def _confirm_image(self, path: str, temporary: bool = True) -> None:
        pic = Gtk.Picture.new_for_filename(path)
        pic.set_size_request(260, 200)
        pic.set_can_shrink(True)
        compat.alert(self, _("Send this image?"), "", [("cancel", _("Cancel"), ""), ("send", _("Send"), "suggested")],
                     lambda r: self.send_files([path]) if r == "send" else (os.unlink(path) if temporary else None),
                     default="send", extra=pic)
