"""One message in the conversation.  Rows are recycled by the list view: bind() fills a row for a message (and
the one before it, for grouping and date separators), unbind() lets it go.  While bound, the row follows the
message's properties (edits, receipts, reactions, downloads) through notify signals."""

from __future__ import annotations

import os
import weakref

from gi.repository import Gio, GLib, GObject, Gtk, Pango

from ..core import colors
from ..core.markup.emoji import emoji_only
from ..core.models import (
    STATUS_DELIVERED,
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_READ,
    STATUS_SENT,
    AttachmentItem,
    MessageItem,
)
from ..i18n import _
from . import render, style, video, widgets

GROUP_WINDOW = 5 * 60 * 1000
STATUS_ICON = {STATUS_PENDING: ("ward-clock-symbolic", "Sending"), STATUS_SENT: ("ward-check-symbolic", "Sent"),
               STATUS_DELIVERED: ("ward-check-double-symbolic", "Delivered"),
               STATUS_READ: ("ward-check-double-symbolic", "Read"), STATUS_FAILED: ("ward-error-symbolic", "Failed")}
ENC_NAMES = {"pq": "PQ", "omemo2": "OMEMO 2", "omemo": "OMEMO", "pgp": "OpenPGP"}
_MIME_ICONS: dict[str, Gio.Icon | None] = {}


def _mime_gicon(mime: str) -> Gio.Icon | None:
    if mime in _MIME_ICONS:
        return _MIME_ICONS[mime]
    ctype = Gio.content_type_from_mime_type(mime or "") or ""
    icon = Gio.content_type_get_symbolic_icon(ctype) if ctype else None
    if len(_MIME_ICONS) > 256:
        _MIME_ICONS.clear()
    _MIME_ICONS[mime] = icon
    return icon


def continues(prev: MessageItem | None, m: MessageItem) -> bool:
    if prev is None or prev.kind in ("status", "system", "call") or m.kind in ("status", "system", "call"):
        return False
    return (prev.direction == m.direction and prev.sender == m.sender and
            0 <= m.timestamp - prev.timestamp < GROUP_WINDOW and widgets.same_day(prev.timestamp, m.timestamp)
            and not m.reply_to)


class MessageRow(Gtk.Box):
    __gtype_name__ = "WardMessageRow"

    def __init__(self, view):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.view = view
        self.msg: MessageItem | None = None
        self._handlers: list[int] = []
        self._att_handlers: list[tuple[AttachmentItem, int]] = []
        self._rebuild_queued = False
        self._rebuild_idle = 0
        self._reveal_idle = 0
        self._dirty_full = False
        self._dirty_meta = False
        self._dirty_reactions = False
        self._dirty_reply = False
        self._animating = False
        self._pending_anim = False
        self._anim_waits = 0
        self._tick_id = 0
        self._layout = ""
        self._col: Gtk.Box | None = None
        self._meta_container: Gtk.Box | None = None
        self._meta_anchor: Gtk.Widget | None = None
        self._bubbles_meta: Gtk.Box | None = None
        self._reactions_widget: Gtk.Widget | None = None
        self._failed_widget: Gtk.Widget | None = None
        self._reply_author_lbl: Gtk.Label | None = None
        self._reply_text_lbl: Gtk.Label | None = None
        self._showing_failed = False
        self._showing_edited = False
        self._att_pics: list[Gtk.Picture] = []
        self._fast_active = False
        self._fast_date_lbl: Gtk.Label | None = None
        self._fast_wrap: Gtk.Box | None = None
        self._fast_col: Gtk.Box | None = None
        self._fast_text_lbl: Gtk.Label | None = None
        self._fast_meta: Gtk.Box | None = None
        self._fast_clock_lbl: Gtk.Label | None = None
        self._fast_lock_icon: Gtk.Image | None = None
        self._fast_status_icon: Gtk.Widget | None = None
        self._fast_lock_kind = ""
        self._fast_showing_edited = False
        # the content is wrapped so a newly sent or received message can slide up into its place
        self.reveal = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.NONE, transition_duration=200,
                                   overflow=Gtk.Overflow.VISIBLE)
        self.reveal.connect("notify::child-revealed", self._on_revealed)
        self.content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.reveal.set_child(self.content)
        self.reveal.set_reveal_child(True)
        self.append(self.reveal)
        self.separator = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.content.append(self.separator)
        self.row = Gtk.Box(spacing=10, css_classes=["message-row"])
        self.content.append(self.row)
        motion = Gtk.EventControllerMotion()
        motion.connect("enter", lambda *_: self._hover(True))
        motion.connect("leave", lambda *_: self._hover(False))
        self.add_controller(motion)
        click = Gtk.GestureClick(button=3)
        click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        click.connect("pressed", self._on_right_click)
        self.add_controller(click)
        press = Gtk.GestureLongPress()
        press.connect("pressed", lambda g, x, y: self.view.message_menu(self, self.msg, x, y))
        self.add_controller(press)
        self.time_hover: Gtk.Label | None = None

    # ------------------------------------------------------------------ binding
    def bind(self, msg: MessageItem, prev: MessageItem | None) -> None:
        self.unbind()
        # rows are recycled: always start visible and without a transition from the previous message
        self.reveal.set_transition_type(Gtk.RevealerTransitionType.NONE)
        self.reveal.set_reveal_child(True)
        self.row.remove_css_class("animate-pending")
        self.row.remove_css_class("animate-enter")
        self.msg = msg
        for prop in ("body", "edited", "retracted", "status", "error", "reactions-rev", "attachments-rev",
                     "trust", "selected", "reply-preview"):
            self._handlers.append(msg.connect("notify::" + prop, self._changed))
        self._build(prev)

    def _reset_dirty(self) -> None:
        self._dirty_full = False
        self._dirty_meta = False
        self._dirty_reactions = False
        self._dirty_reply = False

    def _clear_build_refs(self) -> None:
        self.time_hover = None
        self._col = None
        self._meta_container = None
        self._meta_anchor = None
        self._bubbles_meta = None
        self._lock_icon: Gtk.Image | None = None
        self._status_icon: Gtk.Widget | None = None
        self._lock_kind = ""
        self._reactions_widget = None
        self._failed_widget = None
        self._reply_author_lbl = None
        self._reply_text_lbl = None
        self._showing_failed = False
        self._showing_edited = False
        self._att_pics: list[Gtk.Picture] = []

    def unbind(self) -> None:
        if self.msg is not None:
            for h in self._handlers:
                if GObject.signal_handler_is_connected(self.msg, h):
                    self.msg.disconnect(h)
        for att, h in self._att_handlers:
            if GObject.signal_handler_is_connected(att, h):
                att.disconnect(h)
        self._handlers = []
        self._att_handlers = []
        self._expanded = False
        self._rebuild_queued = False
        self._reset_dirty()
        if self._fast_active:
            if self._reactions_widget is not None and self._fast_col is not None and \
                    self._reactions_widget.get_parent() is self._fast_col:
                self._fast_col.remove(self._reactions_widget)
            self._fast_lock_icon = self._lock_icon
            self._fast_status_icon = self._status_icon
            self._fast_lock_kind = self._lock_kind
            self._fast_showing_edited = self._showing_edited
        self._clear_build_refs()
        if self._rebuild_idle:
            GLib.source_remove(self._rebuild_idle)
            self._rebuild_idle = 0
        if self._reveal_idle:
            GLib.source_remove(self._reveal_idle)
            self._reveal_idle = 0
        if getattr(self, "_flash_timer", 0):
            GLib.source_remove(self._flash_timer)
            self._flash_timer = 0
        if getattr(self, "_tick_id", 0) and hasattr(self, "row"):
            self.row.remove_tick_callback(self._tick_id)
            self._tick_id = 0
        self._animating = False
        self._pending_anim = False
        self._anim_waits = 0
        self._tick_id = 0
        if hasattr(self, "row"):
            self.row.remove_css_class("animate-pending")
            self.row.remove_css_class("animate-enter")
            self.row.remove_css_class("enc-flash")
        self.msg = None

    def update_selection(self) -> None:
        m = self.msg
        if m is None or not hasattr(self, "row") or m.kind in ("status", "call"):
            return
        if m.selected:
            if not self.row.has_css_class("selected"):
                self.row.add_css_class("selected")
        elif self.row.has_css_class("selected"):
            self.row.remove_css_class("selected")

    def update_highlight(self) -> None:
        m = self.msg
        if m is None or not hasattr(self, "row") or m.kind in ("status", "call"):
            return
        if self.view.highlight_id == m.id:
            if not self.row.has_css_class("highlight"):
                self.row.add_css_class("highlight")
        elif self.row.has_css_class("highlight"):
            self.row.remove_css_class("highlight")

    def _can_update_meta_in_place(self) -> bool:
        m = self.msg
        if m is None or m.kind in ("status", "call") or m.retracted:
            return False
        failed_now = bool(m.status == STATUS_FAILED and m.outgoing)
        return not failed_now and not self._showing_failed

    def _can_update_reactions_in_place(self) -> bool:
        m = self.msg
        return (m is not None and self._col is not None and m.kind not in ("status", "call") and
                not m.retracted and self._layout != "compact")

    def _can_update_reply_in_place(self) -> bool:
        m = self.msg
        return (m is not None and m.kind not in ("status", "call") and m.retracted == 0 and
                self._layout != "compact" and bool(m.reply_to) and
                self._reply_author_lbl is not None and self._reply_text_lbl is not None)

    def _apply_lock_icon(self, icon: Gtk.Image, m: MessageItem) -> None:
        if icon.get_pixel_size() != 14:
            icon.set_pixel_size(14)
        if m.encryption:
            if icon.get_opacity() != 1.0:
                icon.set_opacity(1.0)
            if icon.get_icon_name() != "ward-lock-symbolic":
                icon.set_from_icon_name("ward-lock-symbolic")
            if not icon.has_css_class("message-meta"):
                icon.add_css_class("message-meta")
            if icon.has_css_class("lock-off"):
                icon.remove_css_class("lock-off")
            want_trust = ("trust-" + m.trust) if m.trust in ("undecided", "distrusted") else ""
            for cls in ("trust-undecided", "trust-distrusted"):
                if cls == want_trust:
                    if not icon.has_css_class(cls):
                        icon.add_css_class(cls)
                elif icon.has_css_class(cls):
                    icon.remove_css_class(cls)
            trust = {"verified": _("from a verified device"), "trusted": _("from a trusted device"),
                     "undecided": _("from a device you haven't decided about"),
                     "distrusted": _("from a distrusted device")}.get(m.trust, "")
            tip = (_("Kept on this device only: you have no other device that can read it")
                   if m.extra.get("local_only")
                   else ("%s %s" % (_("Encrypted with %s") % ENC_NAMES.get(m.encryption, m.encryption),
                                    trust)).strip())
            if icon.get_tooltip_text() != tip:
                icon.set_tooltip_text(tip)
        elif m.extra.get("unencrypted"):
            if icon.get_opacity() != 1.0:
                icon.set_opacity(1.0)
            for cls in ("message-meta", "trust-undecided", "trust-distrusted"):
                if icon.has_css_class(cls):
                    icon.remove_css_class(cls)
            if icon.get_icon_name() != "ward-lock-open-symbolic":
                icon.set_from_icon_name("ward-lock-open-symbolic")
            if not icon.has_css_class("lock-off"):
                icon.add_css_class("lock-off")
            tip = _("Not encrypted")
            if icon.get_tooltip_text() != tip:
                icon.set_tooltip_text(tip)
        else:
            # Reserved invisible slot for an outgoing encrypted message while still STATUS_PENDING
            if icon.get_icon_name() != "ward-lock-symbolic":
                icon.set_from_icon_name("ward-lock-symbolic")
            if not icon.has_css_class("message-meta"):
                icon.add_css_class("message-meta")
            if icon.get_opacity() != 0.0:
                icon.set_opacity(0.0)

    def _build_status_stack(self, m: MessageItem) -> Gtk.Overlay:
        # Use a fixed 14x14 Gtk.Overlay toggling child opacity instead of Gtk.Stack/set_from_icon_name,
        # so Sent -> Delivered -> Read never triggers gtk_widget_queue_resize() on GtkListView.
        overlay = Gtk.Overlay()
        overlay.set_size_request(14, 14)
        base = Gtk.Box()
        base.set_size_request(14, 14)
        overlay.set_child(base)
        icons: dict[int, Gtk.Image] = {}
        for st, (icon_name, _tip) in STATUS_ICON.items():
            img = Gtk.Image.new_from_icon_name(icon_name)
            img.set_pixel_size(14)
            img.add_css_class("message-meta")
            if st == STATUS_READ:
                img.add_css_class("trust-trusted")
            elif st == STATUS_FAILED:
                img.add_css_class("trust-distrusted")
            img.set_opacity(1.0 if st == m.status else 0.0)
            overlay.add_overlay(img)
            icons[st] = img
        overlay._status_icons = icons
        overlay._current_status = m.status
        if m.status in STATUS_ICON:
            overlay.set_tooltip_text(_(STATUS_ICON[m.status][1]))
        return overlay

    def _apply_status_icon(self, overlay: Gtk.Widget, m: MessageItem) -> None:
        icons = getattr(overlay, "_status_icons", None)
        if icons is None:
            return
        prev = getattr(overlay, "_current_status", None)
        if prev == m.status:
            return
        if prev in icons:
            icons[prev].set_opacity(0.0)
        if m.status in icons:
            icons[m.status].set_opacity(1.0)
            overlay.set_tooltip_text(_(STATUS_ICON[m.status][1]))
        overlay._current_status = m.status

    def _want_lock_kind(self, m: MessageItem) -> str:
        if m.encryption:
            return "enc"
        if m.extra.get("unencrypted"):
            return "open"
        if m.outgoing:
            return "enc"
        return ""

    def _enc_css_class(self, m: MessageItem) -> str:
        enc = m.encryption
        if not enc and m.outgoing and not m.extra.get("unencrypted") and self.view.chat is not None:
            e2e = getattr(self.view.core, "e2e", None)
            enc = e2e.method(self.view.chat) if e2e is not None else getattr(self.view.chat, "encryption_state", "")
        if enc in ("pq", "pqxdh", "spqr"):
            return "enc-pq"
        if enc in ("omemo", "omemo2", "omemo-legacy"):
            return "enc-omemo"
        return "enc-plain"

    def _apply_enc_css_class(self, m: MessageItem) -> None:
        want = self._enc_css_class(m)
        for cls in ("enc-plain", "enc-omemo", "enc-pq"):
            if cls == want:
                if not self.row.has_css_class(cls):
                    self.row.add_css_class(cls)
            elif self.row.has_css_class(cls):
                self.row.remove_css_class(cls)

    def _update_meta_in_place(self) -> None:
        m = self.msg
        if m is None or self._meta_container is None:
            return
        self._apply_enc_css_class(m)
        now_edited = bool(m.edited)
        want_lock = self._want_lock_kind(m)
        want_status = bool(m.outgoing and m.status in STATUS_ICON)
        can_reuse = (
            now_edited == self._showing_edited
            and want_lock == self._lock_kind
            and (not want_lock or self._lock_icon is not None)
            and want_status == (self._status_icon is not None)
        )
        if can_reuse:
            if self._lock_icon is not None:
                self._apply_lock_icon(self._lock_icon, m)
            if self._status_icon is not None:
                self._apply_status_icon(self._status_icon, m)
            return
        if now_edited != self._showing_edited:
            self.view._layout_changing()
            self._showing_edited = now_edited
        self._lock_icon = None
        self._status_icon = None
        self._lock_kind = ""
        anchor = self._meta_anchor
        child = anchor.get_next_sibling() if anchor is not None else self._meta_container.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._meta_container.remove(child)
            child = nxt
        self._meta_icons(self._meta_container, m)

    def _update_reactions_in_place(self) -> None:
        m = self.msg
        if m is None or self._col is None:
            return
        self.view._layout_changing()
        if self._reactions_widget is not None:
            self._col.remove(self._reactions_widget)
            self._reactions_widget = None
        if m.reactions:
            w = self._reactions(m)
            self._reactions_widget = w
            tail = self._failed_widget or self._bubbles_meta
            if tail is not None:
                self._col.insert_child_after(w, tail.get_prev_sibling())
            else:
                self._col.append(w)

    def _update_reply_in_place(self) -> None:
        m = self.msg
        if m is None or self._reply_author_lbl is None or self._reply_text_lbl is None:
            return
        self._reply_author_lbl.set_text(m.reply_author or _("Reply"))
        self._reply_text_lbl.set_text(m.reply_preview or "…")

    def _changed(self, *args) -> None:
        # Coalesce bursts per frame and update minor property changes in place without rebuilding the row.
        if self.msg is None:
            return
        prop = args[1].name if len(args) >= 2 and args[1] is not None else ""
        if prop == "selected":
            self.update_selection()
            return
        if prop in ("status", "trust", "edited", "error", "encryption") and self._can_update_meta_in_place():
            self._dirty_meta = True
        elif prop == "reactions-rev" and self._can_update_reactions_in_place():
            self._dirty_reactions = True
        elif prop == "reply-preview" and self._can_update_reply_in_place():
            self._dirty_reply = True
        else:
            self._dirty_full = True
        self._rebuild_queued = True
        if not self._rebuild_idle:
            self._rebuild_idle = GLib.idle_add(self._rebuild)

    def _rebuild(self) -> bool:
        if not hasattr(self, "msg"):
            return False
        self._rebuild_idle = 0
        if self._pending_anim or self._animating:
            # Defer status/meta/layout rebuilds until the enter animation finishes so sent messages
            # animate with the exact same uninterrupted smoothness as received messages.
            return False
        self._rebuild_queued = False
        m = self.msg
        if m is None:
            self._reset_dirty()
            return False
        if self._dirty_full:
            self._reset_dirty()
            self.view._layout_changing()
            self._build(self.view.previous(m))
            return False
        if self._dirty_meta:
            self._dirty_meta = False
            self._update_meta_in_place()
        if self._dirty_reactions:
            self._dirty_reactions = False
            self._update_reactions_in_place()
        if self._dirty_reply:
            self._dirty_reply = False
            self._update_reply_in_place()
        return False

    def animate_in(self) -> None:
        """Slide this message up into its place once the viewport has settled at the bottom."""
        gtk_settings = Gtk.Settings.get_default()
        enabled = bool(self.view.settings["appearance.message_animations"])
        if gtk_settings is not None and not gtk_settings.get_property("gtk-enable-animations"):
            enabled = False
        if not enabled:
            self._animating = False
            self._pending_anim = False
            self.reveal.set_transition_type(Gtk.RevealerTransitionType.NONE)
            self.reveal.set_reveal_child(True)
            self.row.remove_css_class("animate-pending")
            self.row.remove_css_class("animate-enter")
            return
        if self._animating or self._pending_anim:
            return
        # Start the subtle slide-up immediately on Frame 0 (never hide at opacity: 0 waiting on ticks,
        # which makes the bottom of the chat look empty for 1-3 frames).
        if self._reveal_idle:
            GLib.source_remove(self._reveal_idle)
            self._reveal_idle = 0
        if getattr(self, "_tick_id", 0):
            self.row.remove_tick_callback(self._tick_id)
            self._tick_id = 0
        self.reveal.set_transition_type(Gtk.RevealerTransitionType.NONE)
        self.reveal.set_reveal_child(True)
        self.row.remove_css_class("animate-pending")
        self.row.remove_css_class("animate-enter")
        self.row.add_css_class("animate-enter")
        if self.msg is not None and (self.msg.outgoing or self._layout in ("cozy", "compact")):
            self.row.remove_css_class("enc-flash")
            self.row.add_css_class("enc-flash")
            if getattr(self, "_flash_timer", 0):
                GLib.source_remove(self._flash_timer)
            self._flash_timer = GLib.timeout_add(2600, self._clear_enc_flash)
        self._pending_anim = False
        self._animating = True
        self._reveal_idle = GLib.timeout_add(250, self._reveal_content)

    def _clear_enc_flash(self) -> bool:
        self._flash_timer = 0
        if hasattr(self, "row"):
            self.row.remove_css_class("enc-flash")
            self.row.remove_css_class("animate-enter")
        return False

    def _vadj_settled(self) -> bool:
        vadj = getattr(self.view, "vadj", None)
        if vadj is None:
            return True
        upper = vadj.get_upper()
        page = vadj.get_page_size()
        if upper <= page:
            return True
        return vadj.get_value() + page >= upper - 1.0

    def _on_anim_tick(self, _widget, _clock) -> bool:
        if not hasattr(self, "row") or self.msg is None:
            self._tick_id = 0
            self._pending_anim = False
            return GLib.SOURCE_REMOVE
        self._anim_waits += 1
        # Wait for at least 1 real GTK layout pass (row allocated & vadj settled at new upper)
        if self._anim_waits < 2 or (not (self.row.get_height() > 0 and self._vadj_settled()) and self._anim_waits < 5):
            return GLib.SOURCE_CONTINUE
        self._tick_id = 0
        self._start_enter_animation(from_tick=True)
        return GLib.SOURCE_REMOVE

    def _start_enter_animation(self, from_tick: bool = False) -> bool:
        self._reveal_idle = 0
        if not hasattr(self, "row") or self.msg is None:
            self._pending_anim = False
            return False
        if not from_tick and not self._vadj_settled() and self._anim_waits < 4:
            self._anim_waits += 1
            self._reveal_idle = GLib.idle_add(self._start_enter_animation, priority=GLib.PRIORITY_HIGH_IDLE + 22)
            return False
        self._pending_anim = False
        self._animating = True
        self.row.remove_css_class("animate-pending")
        self.row.add_css_class("animate-enter")
        self._reveal_idle = GLib.timeout_add(300, self._reveal_content)
        return False

    def _reveal_content(self) -> bool:
        self._reveal_idle = 0
        self._animating = False
        self._pending_anim = False
        self._anim_waits = 0
        self._tick_id = 0
        if hasattr(self, "row"):
            self.row.remove_css_class("animate-pending")
            if not self.row.has_css_class("enc-flash"):
                self.row.remove_css_class("animate-enter")
        if getattr(self, "_rebuild_queued", False) and not getattr(self, "_rebuild_idle", 0) and \
                getattr(self, "msg", None) is not None:
            self._rebuild_idle = GLib.idle_add(self._rebuild)
        return False

    def _on_revealed(self, *_a) -> None:
        if hasattr(self, "reveal") and self.reveal.get_child_revealed() and getattr(self.view, "_stick", False):
            self.view._queue_settle_bottom()

    # ------------------------------------------------------------------ building
    def _try_build_fast_bubble(self, m: MessageItem, prev: MessageItem | None) -> bool:
        settings = self.view.settings
        if settings["appearance.layout"] != "bubbles" or m.kind != "text" or m.retracted:
            return False
        if m.attachments or m.reply_to or m.reactions or (m.status == STATUS_FAILED and m.outgoing):
            return False
        if m.extra.get("decrypt_error") or m.extra.get("unencrypted") or m.extra.get("spoiler") is not None:
            return False
        if self.view.first_unread_id and m.id == self.view.first_unread_id:
            return False
        chat_type = self.view.chat.type if self.view.chat is not None else "chat"
        show_avatar = settings["appearance.avatars"] == "always" or (
            settings["appearance.avatars"] == "groups" and chat_type == "groupchat")
        if (show_avatar or chat_type == "groupchat") and not m.outgoing:
            return False
        body = m.body
        if not body or not body.strip():
            return False
        limit = int(settings["chats.collapse_after"] or 0)
        if limit and body.count("\n") > limit:
            return False
        if emoji_only(body) and settings["appearance.large_emoji"]:
            return False
        nicks = self.view.mention_names() if "@" in body else ()
        doc = render.parsed(m.id, body, m.is_markdown, nicks, settings["chats.markdown_others"])
        if len(doc.blocks) != 1 or not isinstance(doc.blocks[0], render.Paragraph):
            return False
        runs = doc.blocks[0].inlines
        if len(runs) != 1 or runs[0].styles or runs[0].href:
            return False
        plain_text = runs[0].text

        # Disconnect any stale attachment handlers before reusing the row
        for att, handler in self._att_handlers:
            if GObject.signal_handler_is_connected(att, handler):
                att.disconnect(handler)
        self._att_handlers = []
        self._clear_build_refs()
        self._layout = "bubbles"

        if not self._fast_active:
            widgets.clear(self.separator)
            widgets.clear(self.row)
            self._fast_date_lbl = Gtk.Label(css_classes=["date-separator"], visible=False)
            self.separator.append(self._fast_date_lbl)
            self._fast_wrap = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, halign=Gtk.Align.FILL)
            self._fast_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=False,
                                     css_classes=["message-content"])
            self._fast_text_lbl = Gtk.Label(xalign=0, wrap=True, selectable=True, css_classes=["message-text"],
                                            hexpand=True, max_width_chars=90)
            self._fast_text_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            self._fast_meta = Gtk.Box(spacing=4, halign=Gtk.Align.END)
            self._fast_clock_lbl = Gtk.Label(css_classes=["message-time"])
            self._fast_meta.append(self._fast_clock_lbl)
            self._fast_col.append(self._fast_text_lbl)
            self._fast_col.append(self._fast_meta)
            self._fast_wrap.append(self._fast_col)
            self.row.append(self._fast_wrap)
            self.row.set_halign(Gtk.Align.FILL)
            self._fast_lock_icon = None
            self._fast_status_icon = None
            self._fast_lock_kind = ""
            self._fast_showing_edited = False
            self._fast_active = True

        show_date = prev is None or not widgets.same_day(prev.timestamp, m.timestamp)
        if show_date:
            self._fast_date_lbl.set_text(widgets.day_label(m.timestamp))
        self._fast_date_lbl.set_visible(show_date)

        cont = continues(prev, m)
        for cls, want in (("first", not cont), ("outgoing", bool(m.outgoing)), ("selected", bool(m.selected)),
                          ("highlight", self.view.highlight_id == m.id), ("mention", bool(m.mentions_me)),
                          ("hovered", False)):
            if want:
                if not self.row.has_css_class(cls):
                    self.row.add_css_class(cls)
            elif self.row.has_css_class(cls):
                self.row.remove_css_class(cls)

        self._fast_wrap.set_margin_start(48 if m.outgoing else 0)
        self._fast_wrap.set_margin_end(0 if m.outgoing else 48)
        self._fast_col.set_halign(Gtk.Align.END if m.outgoing else Gtk.Align.START)
        if self._fast_text_lbl.get_text() != plain_text:
            self._fast_text_lbl.set_text(plain_text)
        self._fast_text_lbl.select_region(0, 0)
        self._fast_clock_lbl.set_text(widgets.clock(m.timestamp, settings))

        self._col = self._fast_col
        self._meta_container = self._fast_meta
        self._meta_anchor = self._fast_clock_lbl
        self._bubbles_meta = self._fast_meta
        self._lock_icon = self._fast_lock_icon
        self._status_icon = self._fast_status_icon
        self._lock_kind = self._fast_lock_kind
        self._showing_edited = self._fast_showing_edited
        self._update_meta_in_place()
        self._fast_lock_icon = self._lock_icon
        self._fast_status_icon = self._status_icon
        self._fast_lock_kind = self._lock_kind
        self._fast_showing_edited = self._showing_edited
        return True

    def _build(self, prev: MessageItem | None) -> None:
        m = self.msg
        if self._try_build_fast_bubble(m, prev):
            return
        self._fast_active = False
        self._fast_date_lbl = None
        self._fast_wrap = None
        self._fast_col = None
        self._fast_text_lbl = None
        self._fast_meta = None
        self._fast_clock_lbl = None
        self._fast_lock_icon = None
        self._fast_status_icon = None
        self._fast_lock_kind = ""
        self._fast_showing_edited = False
        # Every build creates new widgets and connects a fresh handler to each attachment. Dropping the old
        # ones here matters: a row is rebuilt on every status or reaction change, and the handlers used to pile
        # up on the attachment (each one pointing at a widget that no longer exists), so one more rebuild ran
        # for every past rebuild.
        for att, handler in self._att_handlers:
            if GObject.signal_handler_is_connected(att, handler):
                att.disconnect(handler)
        self._att_handlers = []
        widgets.clear(self.separator)
        widgets.clear(self.row)
        self._clear_build_refs()
        settings = self.view.settings
        layout = settings["appearance.layout"]
        self._layout = layout
        for c in ("first", "outgoing", "selected", "highlight", "mention", "hovered"):
            self.row.remove_css_class(c)
        # date separator and "new messages" line
        if prev is None or not widgets.same_day(prev.timestamp, m.timestamp):
            self.separator.append(Gtk.Label(label=widgets.day_label(m.timestamp), css_classes=["date-separator"]))
        if self.view.first_unread_id and m.id == self.view.first_unread_id:
            line = Gtk.Box(spacing=8, css_classes=["new-messages"], margin_start=12, margin_end=12)
            line.append(Gtk.Separator(hexpand=True, valign=Gtk.Align.CENTER))
            line.append(Gtk.Label(label=_("New messages")))
            line.append(Gtk.Separator(hexpand=True, valign=Gtk.Align.CENTER))
            self.separator.append(line)
        if m.kind == "status":
            self.row.append(Gtk.Label(label=m.body, css_classes=["status-line"], hexpand=True, wrap=True))
            return
        if m.kind == "call":
            self.row.append(self._call_line(m))
            return
        cont = continues(prev, m)
        if not cont:
            self.row.add_css_class("first")
        if m.outgoing:
            self.row.add_css_class("outgoing")
        if m.selected:
            self.row.add_css_class("selected")
        if m.mentions_me:
            self.row.add_css_class("mention")
        if self.view.highlight_id == m.id:
            self.row.add_css_class("highlight")
        self._apply_enc_css_class(m)
        dark = style.is_dark()
        if layout == "compact":
            self._build_compact(m, dark)
            return
        chat_type = self.view.chat.type if self.view.chat is not None else "chat"
        show_avatar = settings["appearance.avatars"] == "always" or (
            settings["appearance.avatars"] == "groups" and chat_type == "groupchat")
        if show_avatar or layout == "bubbles":
            if not cont and (show_avatar and not (layout == "bubbles" and m.outgoing)):
                av = widgets.Avatar(36, self.view.display_name(m), self.view.avatar_path(m))
                av.set_valign(Gtk.Align.START)
                av.set_margin_top(2)
                self.row.append(av)
            elif show_avatar and not (layout == "bubbles" and m.outgoing):
                spacer = Gtk.Label(css_classes=["message-time"], width_chars=6, xalign=0.5, valign=Gtk.Align.START)
                if settings["appearance.timestamps"] != "off":
                    spacer.set_text(widgets.clock(m.timestamp, settings))
                    spacer.set_opacity(0 if settings["appearance.timestamps"] == "hover" else 1)
                self.time_hover = spacer
                spacer.set_size_request(36, -1)
                self.row.append(spacer)
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True,
                      css_classes=["message-content"] if layout == "bubbles" else [])
        self._col = col
        if layout == "bubbles":
            col.set_hexpand(False)
            col.set_halign(Gtk.Align.END if m.outgoing else Gtk.Align.START)
            self.row.set_halign(Gtk.Align.FILL)
            # Use a vertical Gtk.Box with halign=FILL so it spans the row width (preventing off-screen clipping)
            # while still respecting col's horizontal halign (END for outgoing, START for incoming).
            wrap = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, halign=Gtk.Align.FILL)
            if m.outgoing:
                wrap.set_margin_start(48)
            else:
                wrap.set_margin_end(48)
            wrap.append(col)
            self.row.append(wrap)
        else:
            self.row.append(col)
        bubbles = layout == "bubbles"
        if not cont and (not bubbles or (chat_type == "groupchat" and not m.outgoing)):
            col.append(self._header(m, with_meta=not bubbles, dark=dark))
        if m.reply_to and m.retracted == 0:
            col.append(self._reply_preview(m))
        col.append(self._content(m, dark=dark))
        # A deleted message keeps no media: the attachments (and the image bubble they
        # draw) belong to the message that was there, not to its tombstone.
        if not m.retracted:
            for att in m.attachments:
                col.append(self._attachment(m, att))
        if m.reactions:
            rw = self._reactions(m)
            self._reactions_widget = rw
            col.append(rw)
        if m.status == STATUS_FAILED and m.outgoing:
            fw = self._failed(m)
            self._failed_widget = fw
            self._showing_failed = True
            col.append(fw)
        if layout == "bubbles":
            meta = Gtk.Box(spacing=4, halign=Gtk.Align.END)
            clock_lbl = Gtk.Label(label=widgets.clock(m.timestamp, settings), css_classes=["message-time"])
            meta.append(clock_lbl)
            self._meta_container = meta
            self._meta_anchor = clock_lbl
            self._bubbles_meta = meta
            self._meta_icons(meta, m)
            col.append(meta)

    def _call_line(self, m: MessageItem) -> Gtk.Widget:
        """A call: who called, how it ended or how long it lasted, and a button to call back."""
        c = m.extra.get("call") or {}
        video = "video" in (c.get("media") or [])
        missed = c.get("end") in ("missed",) and not c.get("outgoing")
        box = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER, hexpand=True, css_classes=["call-line"] + (
            ["missed"] if missed else []))
        icon = "camera-video-symbolic" if video else ("call-missed-symbolic" if missed else (
            "call-outgoing-symbolic" if c.get("outgoing") else "call-incoming-symbolic"))
        box.append(Gtk.Image(icon_name=icon))
        # lines from before calls were rebuilt carry their summary as the body, with no "end"
        text = self.view.core.calls.summary(m.extra) if c.get("end") or not m.body else m.body
        box.append(Gtk.Label(label=text))
        box.append(Gtk.Label(label=widgets.clock(m.timestamp, self.view.settings), css_classes=["message-time"]))
        if self.view.core.calls.available() and self.view.chat is not None and self.view.chat.type == "chat":
            back = Gtk.Button(icon_name="call-start-symbolic" if not video else "camera-video-symbolic",
                              css_classes=["flat", "circular"], tooltip_text=_("Call back"))
            back.connect("clicked", lambda *_: self.view.start_call(video))
            box.append(back)
        return box

    def _build_compact(self, m: MessageItem, dark: bool | None = None) -> None:
        line = Gtk.Box(spacing=6, hexpand=True)
        if self.view.settings["appearance.timestamps"] != "off":
            line.append(Gtk.Label(label=widgets.clock(m.timestamp, self.view.settings), css_classes=["message-time"],
                                  valign=Gtk.Align.START))
        name = Gtk.Label(css_classes=["message-sender"], valign=Gtk.Align.START)
        name.set_markup(self._name_markup(m, dark) + ("" if m.kind == "me" else ":"))
        line.append(name)
        line.append(self._content(m, dark=dark))
        self.row.append(line)
        if not m.retracted:
            for att in m.attachments:
                self.row.append(self._attachment(m, att))

    def _name_markup(self, m: MessageItem, dark: bool | None = None) -> str:
        name = self.view.display_name(m)
        if self.view.settings["appearance.nick_colors"]:
            chat_type = self.view.chat.type if self.view.chat is not None else "chat"
            key = m.sender_jid or m.sender if chat_type != "groupchat" else m.sender
            col = colors.hex_color(key or name, style.is_dark() if dark is None else dark)
            return "<span foreground='%s'>%s</span>" % (col, widgets.escape(name))
        return widgets.escape(name)

    def _header(self, m: MessageItem, with_meta: bool = True, dark: bool | None = None) -> Gtk.Widget:
        head = Gtk.Box(spacing=6)
        name = Gtk.Label(css_classes=["message-sender"], xalign=0, ellipsize=Pango.EllipsizeMode.END)
        name.set_markup(self._name_markup(m, dark))
        head.append(name)
        if not with_meta:
            return head
        anchor: Gtk.Widget = name
        if self.view.settings["appearance.timestamps"] != "off":
            t = Gtk.Label(label=widgets.clock(m.timestamp, self.view.settings), css_classes=["message-time"])
            dt = GLib.DateTime.new_from_unix_local(m.timestamp // 1000)
            if dt is not None:
                t.set_tooltip_text(dt.format("%c") or "")
            head.append(t)
            anchor = t
        self._meta_container = head
        self._meta_anchor = anchor
        self._meta_icons(head, m)
        return head

    def _meta_icons(self, box: Gtk.Box, m: MessageItem) -> None:
        self._showing_edited = bool(m.edited)
        self._lock_icon = None
        self._status_icon = None
        self._lock_kind = self._want_lock_kind(m)
        if self._lock_kind:
            icon = Gtk.Image()
            self._apply_lock_icon(icon, m)
            self._lock_icon = icon
            box.append(icon)
        if m.extra.get("silent"):
            box.append(Gtk.Image(icon_name="notifications-disabled-symbolic", pixel_size=12,
                                 css_classes=["message-meta"], tooltip_text=_("Sent silently")))
        if m.edited:
            ed = Gtk.Button(label=_("edited"), css_classes=["flat", "message-meta"], valign=Gtk.Align.CENTER)
            ed.connect("clicked", lambda *_: self.view.show_edit_history(m))
            box.append(ed)
        if m.outgoing and m.status in STATUS_ICON:
            stack = self._build_status_stack(m)
            self._status_icon = stack
            box.append(stack)

    def _reply_preview(self, m: MessageItem) -> Gtk.Widget:
        btn = Gtk.Button(css_classes=["flat", "reply-preview"], halign=Gtk.Align.START)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        author_lbl = Gtk.Label(label=m.reply_author or _("Reply"), css_classes=["author"], xalign=0)
        text_lbl = Gtk.Label(label=m.reply_preview or "…", css_classes=["text"], xalign=0,
                             ellipsize=Pango.EllipsizeMode.END, max_width_chars=60)
        self._reply_author_lbl = author_lbl
        self._reply_text_lbl = text_lbl
        box.append(author_lbl)
        box.append(text_lbl)
        btn.set_child(box)
        btn.set_tooltip_text(_("Go to the original message"))
        btn.connect("clicked", lambda *_: self.view.jump_to(m.reply_target or 0, m.reply_to))
        return btn

    def _content(self, m: MessageItem, dark: bool | None = None) -> Gtk.Widget:
        if m.retracted:
            text = {1: _("This message was deleted"), 2: _("You deleted this message"),
                    3: _("Removed by a moderator")}.get(m.retracted, _("Deleted"))
            if m.retracted == 3 and m.extra.get("moderation_reason"):
                text += ": " + m.extra["moderation_reason"]
            return Gtk.Label(label=text, css_classes=["message-deleted"], xalign=0)
        if m.extra.get("decrypt_error"):
            lbl = Gtk.Label(label=m.extra["decrypt_error"], css_classes=["message-error"], xalign=0, wrap=True)
            return lbl
        body = m.body
        if not body.strip():
            return Gtk.Box()
        action = m.kind == "me"
        if action:
            body = "%s %s" % (self.view.display_name(m), body[4:])
        settings = self.view.settings
        # The body is the source of truth: outgoing messages and older rows may have no emoji_only flag in
        # their stored extra, and edits change the body without touching it.
        if emoji_only(m.body) and settings["appearance.large_emoji"]:
            lbl = Gtk.Label(label=body, xalign=0, css_classes=["message-text", "emoji-only"], selectable=True)
            return lbl
        nicks = self.view.mention_names() if "@" in body else ()
        doc = render.parsed(m.id, body, m.is_markdown, nicks, settings["chats.markdown_others"])
        r = render.Renderer(on_link=self.view.on_link, dark=style.is_dark() if dark is None else dark,
                            action=action, on_code_copy=self.view.on_code_copy,
                            on_task_toggle=(lambda idx, msg=m: self.view.toggle_task(msg, idx))
                            if hasattr(self.view, "toggle_task") else None)
        w = r.build(doc)
        if m.extra.get("unencrypted"):
            w.add_css_class("message-unencrypted")
            w.set_tooltip_text(_("This message was not encrypted, although this chat is"))
        if m.extra.get("spoiler") is not None:
            exp = Gtk.Expander(label=m.extra.get("spoiler") or _("Spoiler"), css_classes=["spoiler-hint"])
            exp.set_child(w)
            return exp
        limit = int(settings["chats.collapse_after"] or 0)
        if limit and body.count("\n") > limit and not getattr(self, "_expanded", False):
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            # EXTERNAL, not NEVER: with NEVER the scroller asks for its child's full height and the limit does
            # nothing.  The width follows the content, so code is not squeezed while collapsed.
            sc = Gtk.ScrolledWindow(vscrollbar_policy=Gtk.PolicyType.EXTERNAL,
                                    hscrollbar_policy=Gtk.PolicyType.NEVER,
                                    propagate_natural_width=True, propagate_natural_height=True)
            sc.set_child(w)
            sc.set_max_content_height(limit * 22)
            sc.set_min_content_height(limit * 22)   # the message is longer than this, and a list row gets the minimum
            box.append(sc)
            more = Gtk.Button(label=_("Show more"), css_classes=["flat"], halign=Gtk.Align.START)

            def expand(_b):
                self._expanded = True
                self._changed()
            more.connect("clicked", expand)
            box.append(more)
            return box
        if limit and body.count("\n") > limit:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            box.append(w)
            less = Gtk.Button(label=_("Show less"), css_classes=["flat"], halign=Gtk.Align.START)

            def collapse(_b):
                self._expanded = False
                self._changed()
            less.connect("clicked", collapse)
            box.append(less)
            return box
        return w

    def _attachment(self, m: MessageItem, att: AttachmentItem) -> Gtk.Widget:
        self._att_handlers.append((att, att.connect("notify::state", lambda *_: self._changed())))
        thumb = att.thumbnail if att.thumbnail and os.path.exists(att.thumbnail) else ""
        if att.is_image:
            path = "" if thumb else (att.local_path if att.local_path and os.path.exists(att.local_path) else "")
        else:
            path = att.local_path if att.local_path and os.path.exists(att.local_path) else ""
        if att.is_image and (path or thumb):
            img_path = thumb or path
            tex = widgets.cached_texture(img_path, widgets.IMAGE_PIXELS)
            pic = Gtk.Picture.new_for_paintable(tex) if tex is not None else Gtk.Picture()
            pic.set_can_shrink(True)
            pic.set_content_fit(Gtk.ContentFit.COVER if hasattr(Gtk, "ContentFit") else 0)
            w = max(att.width or 320, 1)
            h = max(att.height or 240, 1)
            scale = min(320 / w, 280 / h, 1.0)
            pic.set_size_request(max(80, int(w * scale)), max(60, int(h * scale)))
            pic.add_css_class("attachment-image")
            btn = Gtk.Button(css_classes=["flat"], halign=Gtk.Align.START)
            btn.set_child(pic)
            btn.set_tooltip_text(att.name)
            btn.connect("clicked", lambda *_: self.view.open_attachment(m, att))
            if tex is None:
                # Keep the Python Gtk.Picture wrapper alive while this row is bound to m; otherwise PyGObject
                # drops the wrapper as soon as _attachment() returns and pic_ref() becomes None before _on_tex runs.
                self._att_pics.append(pic)
                row_ref = weakref.ref(self)
                pic_ref = weakref.ref(pic)
                fallback_path = att.local_path if thumb and att.local_path and att.local_path != thumb and os.path.exists(att.local_path) else ""
                tried_fallback = False

                def _on_tex(loaded) -> None:
                    nonlocal tried_fallback
                    r = row_ref()
                    p = pic_ref()
                    if r is None or p is None or getattr(r, "msg", None) is not m:
                        return
                    if p.get_parent() is None:
                        return
                    if loaded is None:
                        if fallback_path and not tried_fallback:
                            tried_fallback = True
                            widgets.texture_async(fallback_path, widgets.IMAGE_PIXELS, _on_tex)
                        return
                    if getattr(r.view, "_stick", False):
                        r.view._layout_changing()
                    p.set_paintable(loaded)
                    if getattr(r.view, "_stick", False):
                        r.view._queue_settle_bottom()

                widgets.texture_async(img_path, widgets.IMAGE_PIXELS, _on_tex)
            return btn
        external_audio = att.is_audio and (att.mime == "audio/mpeg" or path.lower().endswith(".mp3"))
        if path and (att.is_audio or att.is_video) and not external_audio:
            return video.attachment(path, att.is_video, lambda: self.view.save_attachment(m, att))
        card = Gtk.Box(spacing=10, css_classes=["attachment-card"], halign=Gtk.Align.START)
        gicon = _mime_gicon(att.mime or "")
        card.append(Gtk.Image.new_from_gicon(gicon) if gicon else Gtk.Image.new_from_icon_name("text-x-generic"))
        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        info.append(Gtk.Label(label=att.name or _("File"), xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE,
                              max_width_chars=36))
        sub = widgets.human(att.size) if att.size else ""
        if att.encrypted:
            sub = (sub + " · " if sub else "") + _("encrypted")
        if att.state == "failed":
            sub = att.error or _("Failed")
        info.append(Gtk.Label(label=sub, xalign=0, css_classes=["message-meta"]))
        card.append(info)
        if att.state in ("downloading", "uploading"):
            bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER, hexpand=True)
            bar.set_size_request(80, -1)
            self._att_handlers.append((att, att.connect("notify::progress",
                                                        lambda a, _p: bar.set_fraction(a.progress))))
            card.append(bar)
            cancel = Gtk.Button(icon_name="window-close-symbolic", css_classes=["flat", "circular"],
                                tooltip_text=_("Cancel"))
            cancel.connect("clicked", lambda *_: self.view.core.files.cancel(att))
            card.append(cancel)
        elif path:
            # GTK's Gtk.Video feeds audio through GStreamer's decodebin3. In some GStreamer
            # releases an MP3 without a collection triggers an assertion there and aborts the
            # whole app. Play MP3 in the system player instead; OGG/Opus and video keep the
            # in-app player.
            op = Gtk.Button(
                icon_name="media-playback-start-symbolic" if external_audio else "document-open-symbolic",
                css_classes=["flat", "circular"],
                tooltip_text=_("Play in system player") if external_audio else _("Open"))
            op.connect("clicked", lambda *_: widgets.open_file(self, path, att.mime))
            card.append(op)
            sv = Gtk.Button(icon_name="document-save-symbolic", css_classes=["flat", "circular"],
                            tooltip_text=_("Save as…"))
            sv.connect("clicked", lambda *_: self.view.save_attachment(m, att))
            card.append(sv)
        elif att.url:
            dl = Gtk.Button(icon_name="folder-download-symbolic", css_classes=["flat", "circular"],
                            tooltip_text=_("Download"))
            dl.connect("clicked", lambda *_: self.view.download(m, att))
            card.append(dl)
        return card

    def _reactions(self, m: MessageItem) -> Gtk.Widget:
        from . import compat

        box = compat.wrap_box(4)
        for emoji, who, mine in m.reactions:
            b = Gtk.ToggleButton(label="%s %d" % (emoji, len(who)), active=mine, css_classes=["reaction"] +
                                 (["mine"] if mine else []))
            b.set_tooltip_text(", ".join(who))
            b.connect("clicked", lambda _b, e=emoji: self.view.react(m, e))
            compat.wrap_append(box, b)
        return box

    def _failed(self, m: MessageItem) -> Gtk.Widget:
        box = Gtk.Box(spacing=6)
        box.append(Gtk.Label(label=m.error or _("Not sent"), css_classes=["message-error"], wrap=True, xalign=0,
                             hexpand=True))
        retry = Gtk.Button(label=_("Retry"), css_classes=["flat"])
        retry.connect("clicked", lambda *_: self.view.retry(m))
        box.append(retry)
        return box

    # ------------------------------------------------------------------ hover and menu
    def _hover(self, inside: bool) -> None:
        if hasattr(self.view, "on_row_hover"):
            self.view.on_row_hover(self, inside)
        if self.time_hover is not None and self.view.settings["appearance.timestamps"] == "hover":
            self.time_hover.set_opacity(1 if inside else 0)

    def _on_right_click(self, gesture, n, x, y) -> None:
        if self.msg is not None and self.msg.kind != "status":
            # Claim in CAPTURE phase so child selectable labels / code views don't show GTK's own menu.
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self.view.message_menu(self, self.msg, x, y)


GObject.type_register(MessageRow)
