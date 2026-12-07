"""The open chat: header (who, presence or topic, encryption state), banners for what needs a decision, the
message list (a recycling Gtk.ListView over the chat's MessageList), the members panel of groups, in-chat search
and the composer."""

from __future__ import annotations

import logging
import os
import shutil

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Graphene, Gtk, Pango

from ..core import search as search_mod
from ..core.markup.emoji import emoji_only
from ..core.models import AttachmentItem, ChatItem, MessageItem
from ..i18n import _, ngettext
from . import compat, lifetime, render, widgets
from .composer import Composer
from .members import MembersPanel
from .message_row import MessageRow

log = logging.getLogger("ward.gui")

ENC_ICONS = {"pq": ("ward-lock-symbolic", ""), "omemo": ("ward-lock-symbolic", ""),
             "omemo-legacy": ("ward-lock-symbolic", "trust-undecided"),
             "pgp": ("ward-key-symbolic", ""), "plain": ("ward-lock-open-symbolic", "lock-off"),
             "blocked": ("ward-shield-warning-symbolic", "trust-distrusted")}
ENC_TITLES = {"pq": "Encrypted with PQ (PQXDH + SPQR)", "omemo": "Encrypted with OMEMO",
              "omemo-legacy": "Encrypted with legacy OMEMO", "pgp": "Encrypted with OpenPGP",
              "plain": "Not encrypted", "blocked": "Can't send encrypted"}


def selected_text(widget: Gtk.Widget) -> str:
    """Text the user selected in a message's labels or code views, for Copy in the message menu."""
    if isinstance(widget, Gtk.Label) and widget.get_selectable():
        ok, start, end = widget.get_selection_bounds()
        if ok and end > start:
            return widget.get_text()[start:end]
    if isinstance(widget, Gtk.TextView):
        buf = widget.get_buffer()
        bounds = buf.get_selection_bounds()
        if len(bounds) == 2:
            return buf.get_text(bounds[0], bounds[1], False)
        return ""
    child = widget.get_first_child()
    parts = []
    while child is not None:
        t = selected_text(child)
        if t:
            parts.append(t)
        child = child.get_next_sibling()
    return "\n".join(parts)


KEEP_MESSAGES = 100     # of a chat no longer shown
VIEW_WINDOW = 60        # sliding window size for bubbles/cozy (strictly below GTK4's 200-item cache cliff)
VIEW_WINDOW_COMPACT = 160  # larger sliding window for compact (IRC) mode
PREWARM_RADIUS = 200    # messages prewarmed above and below the active window
PREWARM_BATCH = 16      # messages prewarmed per low-priority idle slice
PREWARM_MAX_IMAGES = 24 # max image/video thumbnails decoded per prewarm pass (protects visible LRU)


class ConversationView(Gtk.Box):
    __gtype_name__ = "WardConversationView"

    def __init__(self, window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.window = window
        self.core = window.core
        self.settings = self.core.settings
        self.chat: ChatItem | None = None
        self.ml = None
        self._view_store: Gio.ListStore | None = None
        self._view_offset = 0
        self._prewarm_idle = 0
        self._prewarm_indices: list[int] = []
        self._prewarm_images = 0
        self._resizing = False      # set_narrow() is moving the members panel, not the user
        self.first_unread_id = 0
        self.highlight_id = 0
        self.rows: dict[int, MessageRow] = {}
        self._animate_ids: set[int] = set()      # messages that arrived while at the bottom, to slide in
        self._chat_handlers: list[tuple[object, int]] = []
        self._stick = True
        self._loading_older = False
        self._menu_msg: MessageItem | None = None
        self._menu_selection = ""
        self._code_toast: Adw.Toast | None = None
        self._last_value = 0.0          # the adjustment, to tell the user scrolling from the list relaying out
        self._last_upper = 0.0
        self._last_page_size = 0.0
        self._user_scroll_until = 0
        self._unstick_source = 0        # the one pending "did the user scroll away?" check
        self._scroll_idle = 0
        self._settle_idle = 0
        self._settle_sources: list[int] = []
        self._jump_visible = False
        self._unseen_below = 0
        self._auto_until = 0            # a programmatic scroll: its layout settling is not the user scrolling
        self._layout_until = 0          # rows being rebuilt: their measurement moves the view too
        self._programmatic_scroll = False
        self._open_seq = 0
        self._reveal_idle = 0
        self._load_older_timer = 0
        self._highlight_timer = 0
        self._search_timer = 0
        self._search_fill_idle = 0
        self._search_seq = 0
        self._last_search_key: tuple[int, str] | None = None
        self._last_result_keys: list[tuple[int, str]] | None = None
        self._mark_read_key: tuple[int, int] | None = None

        self.toolbar = Adw.ToolbarView()
        self.append(self.toolbar)
        self.toolbar.set_vexpand(True)
        self._build_header()
        self._build_banner()
        self._build_search()
        self._build_list()
        self.scheduled_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, visible=False,
                                     margin_start=12, margin_end=12, margin_top=4, margin_bottom=6)
        self.append(self.scheduled_box)
        # not Adw.ToolbarView.add_bottom_bar(): it wraps the bar in a Gtk.WindowHandle, and dragging in the
        # composer then moved the window instead of selecting text
        self.composer = Composer(self)
        self.append(self.composer)
        self._build_actions()

        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect("drop", self._on_drop)
        self.add_controller(drop)
        lifetime.watch(self.settings, "changed", self._on_setting)
        if hasattr(self.core, "messaging") and hasattr(self.core.messaging, "connect"):
            lifetime.watch(self.core.messaging, "scheduled-changed", lambda *_: self._refresh_scheduled())
        self._apply_layout()

    # ================================================================== building
    def _build_header(self) -> None:
        self.header = Adw.HeaderBar()
        self.toolbar.add_top_bar(self.header)
        self.sidebar_button = Gtk.Button(icon_name="sidebar-show-symbolic", css_classes=["flat"])
        self.sidebar_button.connect("clicked", lambda *_: self.window.toggle_sidebar())
        self.header.pack_start(self.sidebar_button)
        self.resync_button = Gtk.Button(icon_name="view-refresh-symbolic", css_classes=["flat"],
                                        tooltip_text=_("Re-sync chat history from the server"),
                                        sensitive=False)
        self.resync_button.connect("clicked", lambda *_: self._resync_history())
        self.header.pack_start(self.resync_button)
        self.window.split.connect("notify::show-sidebar", lambda *_: self._update_sidebar_button())
        self._update_sidebar_button()
        self.title_button = Gtk.Button(css_classes=["flat"])
        tb = Gtk.Box(spacing=8)
        self.title_avatar = widgets.Avatar(28)
        tb.append(self.title_avatar)
        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
        self.title_label = Gtk.Label(css_classes=["title"], xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.subtitle_label = Gtk.Label(css_classes=["subtitle"], xalign=0, ellipsize=Pango.EllipsizeMode.END)
        texts.append(self.title_label)
        texts.append(self.subtitle_label)
        tb.append(texts)
        self.title_button.set_child(tb)
        self.title_button.set_tooltip_text(_("Details"))
        self.title_button.connect("clicked", lambda *_: self.show_details())
        self.header.set_title_widget(self.title_button)
        self._update_sidebar_button()

        self.menu_button = Gtk.MenuButton(icon_name="view-more-symbolic", tooltip_text=_("Chat menu"))
        self.header.pack_end(self.menu_button)
        self.members_button = Gtk.ToggleButton(icon_name="ward-members-symbolic", tooltip_text=_("Members"))
        self.members_button.connect("toggled", self._on_members_toggled)
        self.header.pack_end(self.members_button)
        # adding people to a group: in the top bar beside its members (and in the chat menu on narrow windows)
        self.invite_button = Gtk.Button(icon_name="contact-new-symbolic", tooltip_text=_("Invite to this group…"),
                                        action_name="chat.invite", visible=False)
        self.header.pack_end(self.invite_button)
        self.search_button = Gtk.ToggleButton(icon_name="system-search-symbolic", tooltip_text=_("Search (Ctrl+F)"))
        self.header.pack_end(self.search_button)
        self.enc_button = Gtk.MenuButton(tooltip_text=_("Encryption"))
        self.enc_popover = Gtk.Popover()
        self.enc_popover.connect("show", lambda *_: self._fill_encryption_popover())
        self.enc_button.set_popover(self.enc_popover)
        self.header.pack_end(self.enc_button)
        self.video_call_button = Gtk.Button(icon_name="camera-video-symbolic", css_classes=["flat"],
                                            tooltip_text=_("Start a video call"), visible=False)
        self.video_call_button.connect("clicked", lambda *_: self.window.start_call(self.chat, True))
        self.header.pack_end(self.video_call_button)
        self.call_button = Gtk.Button(icon_name="call-start-symbolic", css_classes=["flat"],
                                      tooltip_text=_("Start an audio call"), visible=False)
        self.call_button.connect("clicked", lambda *_: self.window.start_call(self.chat, False))
        self.header.pack_end(self.call_button)

    def start_call(self, video: bool) -> None:
        self.window.start_call(self.chat, video)

    def _update_call_buttons(self) -> None:
        """Shown in one-to-one chats; usable when one of the contact's devices online can take the call."""
        chat = self.chat
        show = chat is not None and chat.type == "chat" and self.core.calls.available() and \
            self.settings["calls.enabled"] and self.core.contacts.get(chat.account_id, chat.jid) is not None
        self.call_button.set_visible(show)
        self.video_call_button.set_visible(show)
        if not show:
            return

        async def check():
            media = await self.core.calls.can_call(chat.account_id, chat.jid)
            if not hasattr(self, "call_button") or chat is not self.chat:
                return
            contact = self.core.contacts.get(chat.account_id, chat.jid)
            offline = contact is None or contact.show == "offline"
            why = _("%s is offline") % (chat.name or chat.jid) if offline else \
                _("%s's app can't take calls") % (chat.name or chat.jid)
            self.call_button.set_sensitive("audio" in media)
            self.video_call_button.set_sensitive("video" in media)
            self.call_button.set_tooltip_text(_("Start an audio call") if "audio" in media else why)
            self.video_call_button.set_tooltip_text(_("Start a video call") if "video" in media else why)
        widgets.run(self, check())

    def _resync_history(self) -> None:
        chat = self.chat
        if chat is None:
            return
        session = self.core.sessions.get(chat.account_id)
        if session is None or not session.online:
            compat.toast(self, _("Not connected"))
            return
        archive = chat.jid if chat.type == "groupchat" else None
        if not self.core.history.supported(session, archive):
            compat.toast(self, _("This server has no message archive"))
            return
        widgets.run(self, self.core.history.resync_chat(session, chat),
                    done=lambda _pages: compat.toast(self, _("History re-synced")),
                    error=_("Could not re-sync history"))

    def _update_sidebar_button(self) -> None:
        hidden = not self.window.split.get_show_sidebar()
        self.sidebar_button.set_tooltip_text(_("Show chat list") if hidden else _("Hide chat list"))

    def _build_banner(self) -> None:
        self.banner = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN)
        box = Gtk.Box(spacing=12, css_classes=["conversation-banner"])
        self.banner_icon = Gtk.Image()
        box.append(self.banner_icon)
        self.banner_label = Gtk.Label(xalign=0, wrap=True, hexpand=True)
        self.banner_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        box.append(self.banner_label)
        self.banner_buttons = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER)
        box.append(self.banner_buttons)
        self.banner.set_child(box)
        self.toolbar.add_top_bar(self.banner)

    def _build_search(self) -> None:
        self.search_bar = Gtk.SearchBar(show_close_button=True)
        self.search_entry = Gtk.SearchEntry(hexpand=True, placeholder_text=_("Search this chat (from: has:file "
                                                                             "before: after:)"))
        self.search_bar.set_child(self.search_entry)
        self.search_bar.connect_entry(self.search_entry)
        self.search_button.bind_property("active", self.search_bar, "search-mode-enabled",
                                         GObject.BindingFlags.BIDIRECTIONAL)
        if hasattr(self.search_entry, "set_search_delay"):
            self.search_entry.set_search_delay(80)
        self.search_entry.connect("search-changed", self._on_search)
        self.search_entry.connect("activate", self._on_search_activate)
        self.search_entry.connect("stop-search", lambda *_: self.search_button.set_active(False))
        self.search_bar.connect("notify::search-mode-enabled", self._on_search_mode)
        self.toolbar.add_top_bar(self.search_bar)

    def _build_list(self) -> None:
        self.factory = Gtk.SignalListItemFactory()
        self.factory.connect("setup", self._setup_row)
        self.factory.connect("bind", self._bind_row)
        self.factory.connect("unbind", self._unbind_row)
        self.factory.connect("teardown", widgets.teardown_row)
        self.list = Gtk.ListView(factory=self.factory, css_classes=["message-list"])
        self.list.set_single_click_activate(False)
        self.scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.scroller.set_child(self.list)
        self.vadj = self.scroller.get_vadjustment()
        self.vadj.connect("value-changed", self._on_scrolled)
        self.vadj.connect("notify::upper", self._on_upper)
        self.vadj.connect("notify::page-size", self._on_upper)
        scroll_ctrl = Gtk.EventControllerScroll.new(
            Gtk.EventControllerScrollFlags.VERTICAL | Gtk.EventControllerScrollFlags.KINETIC
        )
        scroll_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        scroll_ctrl.connect("scroll", self._on_user_wheel)
        scroll_ctrl.connect("decelerate", lambda _c, _vx, vy: vy < 0 and self._mark_user_scroll())
        self.scroller.add_controller(scroll_ctrl)
        touch_drag = Gtk.GestureDrag()
        touch_drag.set_touch_only(True)
        touch_drag.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        touch_drag.connect("drag-begin", lambda *_: self._mark_user_scroll())
        self.scroller.add_controller(touch_drag)
        vbar = self.scroller.get_vscrollbar()
        if vbar is not None:
            bar_click = Gtk.GestureClick()
            bar_click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
            bar_click.connect("pressed", lambda *_: self._mark_user_scroll())
            vbar.add_controller(bar_click)

        overlay = Gtk.Overlay()
        overlay.set_child(self.scroller)
        self.list_overlay = overlay
        self._hover_row: MessageRow | None = None
        self._hover_msg: MessageItem | None = None
        self._hover_quick: tuple[str, ...] | None = None
        self._hover_react_btn: Gtk.MenuButton | None = None
        self._row_hovered = False
        self._pill_hovered = False
        self._hover_hide_timer = 0
        self.hover_bar = Gtk.Box(spacing=0, css_classes=["hover-bar"], opacity=0, sensitive=False, visible=False)
        pill_motion = Gtk.EventControllerMotion()
        pill_motion.connect("enter", lambda *_: self._on_pill_hover(True))
        pill_motion.connect("leave", lambda *_: self._on_pill_hover(False))
        self.hover_bar.add_controller(pill_motion)
        overlay.connect("get-child-position", self._position_hover_bar)
        overlay.add_overlay(self.hover_bar)
        overlay.set_measure_overlay(self.hover_bar, False)
        self.jump_button = Gtk.Button(icon_name="go-bottom-symbolic", css_classes=["circular", "osd", "jump-button"],
                                      halign=Gtk.Align.END, valign=Gtk.Align.END, visible=False,
                                      tooltip_text=_("Jump to the latest message"))
        self.jump_button.connect("clicked", lambda *_: self.scroll_to_bottom(force=True))
        overlay.add_overlay(self.jump_button)
        pill_box = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        pill_box.append(Gtk.Image(icon_name="go-down-symbolic"))
        self.new_msg_label = Gtk.Label(label=_("New message"))
        pill_box.append(self.new_msg_label)
        self.new_msg_button = Gtk.Button(child=pill_box, css_classes=["pill", "suggested-action", "new-message-pill"],
                                         tooltip_text=_("Jump to the newest message"))
        self.new_msg_button.connect("clicked", self._on_new_msg_pill_clicked)
        self.new_msg_revealer = Gtk.Revealer(child=self.new_msg_button,
                                             transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN,
                                             transition_duration=160, reveal_child=False,
                                             halign=Gtk.Align.CENTER, valign=Gtk.Align.START)
        overlay.add_overlay(self.new_msg_revealer)
        overlay.set_measure_overlay(self.new_msg_revealer, False)
        self.loading_spinner = compat.spinner()
        self.loading_spinner.set_halign(Gtk.Align.CENTER)
        self.loading_spinner.set_valign(Gtk.Align.START)
        self.loading_spinner.set_margin_top(12)
        self.loading_spinner.set_size_request(24, 24)
        self.loading_spinner.set_visible(False)
        overlay.add_overlay(self.loading_spinner)

        self.empty = Adw.StatusPage(icon_name="ward-chat-symbolic", title=_("No messages yet"),
                                    description=_("Say hello!"))
        self.empty.add_css_class("compact")
        self.results = Gtk.ListBox(css_classes=["boxed-list"], selection_mode=Gtk.SelectionMode.NONE,
                                   margin_start=12, margin_end=12, margin_top=12, margin_bottom=12)
        self.results.connect("row-activated", self._on_result)
        results_sc = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        clamp = Adw.Clamp(maximum_size=720)
        clamp.set_child(self.results)
        results_sc.set_child(clamp)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, vexpand=True)
        self.stack.add_named(overlay, "messages")
        self.stack.add_named(self.empty, "empty")
        self.stack.add_named(results_sc, "results")
        # crossfade on chat switch: SLIDE_UP collapses/resizes GtkListView on every frame and causes layout stutter
        self.reveal = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.NONE,
                                   transition_duration=120, overflow=Gtk.Overflow.HIDDEN)
        self.reveal.connect("notify::child-revealed", self._on_chat_revealed)
        self.reveal.set_child(self.stack)
        self.reveal.set_reveal_child(True)

        self.split = Adw.OverlaySplitView(sidebar_position=Gtk.PackType.END, show_sidebar=False,
                                          max_sidebar_width=300, min_sidebar_width=220)
        self.split.set_content(self.reveal)
        self.members = MembersPanel(self)
        self.split.set_sidebar(self.members)
        self.split.connect("notify::show-sidebar", lambda *_: self.members_button.set_active(
            self.split.get_show_sidebar()))
        self.toolbar.set_content(self.split)

    def _build_actions(self) -> None:
        group = Gio.SimpleActionGroup()
        for name, cb in (("reply", lambda m: self.start_reply(m)),
                         ("copy", lambda m: widgets.copy_text(self, self._menu_selection or m.body)),
                         ("copy-message", lambda m: widgets.copy_text(self, m.body)),
                         ("quote", lambda m: self.composer.quote(m)),
                         ("edit", lambda m: self.composer.start_edit(m)),
                         ("delete-me", self._delete_for_me),
                         ("delete-all", self._delete_for_all),
                         ("moderate", self._moderate),
                         ("forward", self._forward),
                         ("details", self._details),
                         ("select", self._select),
                         ("copy-link", self._copy_link)):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda _a, _p, cb=cb: self._menu_msg is not None and cb(self._menu_msg))
            group.add_action(a)
        # attachments, by their index in the message
        for name, cb in (("save-attachment", self.save_attachment), ("open-attachment", self.open_attachment)):
            a = Gio.SimpleAction.new(name, GLib.VariantType("i"))
            a.connect("activate", lambda _a, p, cb=cb: self._attachment_action(p.get_int32(), cb))
            group.add_action(a)
        self.insert_action_group("msg", group)
        chat_group = Gio.SimpleActionGroup()
        for name, cb in (("details", self.show_details), ("search", lambda: self.search_button.set_active(True)),
                         ("pin", lambda: self._toggle_flag("pinned")),
                         ("archive", lambda: self._toggle_flag("archived")),
                         ("mute", lambda: self._mute(-1)), ("mute-hour", lambda: self._mute(3600)),
                         ("mute-day", lambda: self._mute(86400)), ("unmute", lambda: self._mute(0)),
                         ("clear", self._clear_history), ("close", self._close_chat), ("leave", self._leave),
                         ("invite", self._invite), ("rejoin", self._rejoin), ("devices", self.show_devices)):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda _a, _p, cb=cb: self.chat is not None and cb())
            chat_group.add_action(a)
        self.insert_action_group("chat", chat_group)

    def _attachment_action(self, i: int, cb) -> None:
        m = self._menu_msg
        if m is not None and 0 <= i < len(m.attachments):
            cb(m, m.attachments[i])

    # ================================================================== showing a chat
    def _cancel_hover_timer(self) -> None:
        if getattr(self, "_hover_hide_timer", 0):
            GLib.source_remove(self._hover_hide_timer)
            self._hover_hide_timer = 0

    def _ensure_hover_bar(self) -> None:
        quick = tuple(self.settings["chats.quick_reactions"][:3])
        if self._hover_quick == quick:
            return
        widgets.clear(self.hover_bar)
        for e in quick:
            b = Gtk.Button(label=e, css_classes=["flat"], tooltip_text=_("React with %s") % e)
            b.connect("clicked", lambda _b, e=e: self._hover_msg is not None and self.react(self._hover_msg, e))
            self.hover_bar.append(b)
        more = Gtk.MenuButton(icon_name="ward-react-symbolic", css_classes=["flat"], tooltip_text=_("Add reaction"))
        widgets.emoji_button(more, self.settings,
                             lambda e: self._hover_msg is not None and self.react(self._hover_msg, e),
                             self._schedule_hover_hide)
        self._hover_react_btn = more
        self.hover_bar.append(more)
        reply = Gtk.Button(icon_name="ward-reply-symbolic", css_classes=["flat"], tooltip_text=_("Reply"))
        reply.connect("clicked", lambda *_: self._hover_msg is not None and self.start_reply(self._hover_msg))
        self.hover_bar.append(reply)
        self._hover_quick = quick

    def _on_pill_hover(self, inside: bool) -> None:
        self._pill_hovered = inside
        if inside:
            self._cancel_hover_timer()
        else:
            self._schedule_hover_hide()

    def _schedule_hover_hide(self) -> None:
        self._cancel_hover_timer()
        self._hover_hide_timer = GLib.timeout_add(30, self._check_hover_hide)

    def _hover_picker_open(self) -> bool:
        return getattr(self, "_hover_react_btn", None) is not None and self._hover_react_btn.get_active()

    def _check_hover_hide(self) -> bool:
        self._hover_hide_timer = 0
        if self._row_hovered or self._pill_hovered:
            return False
        if self._hover_picker_open():
            return False
        self._hide_hover_bar()
        return False

    def _hide_hover_bar(self) -> None:
        self._cancel_hover_timer()
        self._row_hovered = False
        self._pill_hovered = False
        if getattr(self, "_hover_row", None) is not None:
            if hasattr(self._hover_row, "row"):
                self._hover_row.row.remove_css_class("hovered")
            self._hover_row = None
        self._hover_msg = None
        if hasattr(self, "hover_bar"):
            self.hover_bar.set_opacity(0)
            self.hover_bar.set_sensitive(False)
            self.hover_bar.set_visible(False)

    def _position_hover_bar(self, _overlay, widget, alloc: Gdk.Rectangle) -> bool:
        if widget is not getattr(self, "hover_bar", None) or getattr(self, "_hover_row", None) is None:
            return False
        ok, pt = self._hover_row.row.compute_point(self.list_overlay, Graphene.Point.zero())
        if not ok:
            return False
        nat = self.hover_bar.get_preferred_size()[1]
        w = max(1, nat.width)
        h = max(28, nat.height)
        ow = max(w, self.list_overlay.get_width())
        alloc.x = max(4, (ow - w) // 2)
        alloc.y = max(2, int(round(pt.y - h + 5)))
        alloc.width = w
        alloc.height = h
        return True

    def on_row_hover(self, row: MessageRow, inside: bool) -> None:
        if not hasattr(self, "hover_bar"):
            return
        if not inside:
            if self._hover_row is row:
                self._row_hovered = False
                self._schedule_hover_hide()
            return
        # Keep the quick reaction bar locked to the active message while its emoji picker is open
        # so moving the pointer across the gap into the popover cannot jump it to another row.
        if self._hover_picker_open() and self._hover_row is not None and self._hover_row is not row:
            return
        msg = row.msg
        if msg is None or msg.retracted or msg.kind == "status":
            self._hide_hover_bar()
            return
        self._cancel_hover_timer()
        if self._hover_row is not None and self._hover_row is not row and hasattr(self._hover_row, "row"):
            self._hover_row.row.remove_css_class("hovered")
        self._hover_row = row
        self._hover_msg = msg
        self._row_hovered = True
        row.row.add_css_class("hovered")
        self._ensure_hover_bar()
        self.hover_bar.set_visible(True)
        self.hover_bar.set_opacity(1)
        self.hover_bar.set_sensitive(True)
        self.list_overlay.queue_allocate()

    def show_chat(self, chat: ChatItem | None) -> None:
        self._hide_hover_bar()
        if chat is self.chat:
            return
        self._open_seq += 1
        seq = self._open_seq
        self._detach()
        old_ml = self.ml
        self.ml = None
        self._view_store = None
        self._view_offset = 0
        if chat is None:
            self.list.set_model(None)
        self.rows.clear()
        if old_ml is not None:
            if chat is None:
                # once the list view has let go of it: keep only the newest messages of the chat we leave
                GLib.idle_add(self._trim_old_ml, old_ml)
            else:
                self._pending_trim_ml = old_ml
        self.chat = chat
        self._animate_ids.clear()
        self._set_new_msg_pill(0)
        self.first_unread_id = 0
        self.highlight_id = 0
        self._last_value = 0.0
        self._auto_until = 0
        self._layout_until = 0
        self._mark_read_key = None
        self._last_search_key = None
        self._last_result_keys = None
        if chat is None:
            self.composer.set_chat(None)
            self._refresh_scheduled()
            self.reveal.set_transition_type(Gtk.RevealerTransitionType.NONE)
            self.reveal.set_reveal_child(True)
            return
        for prop in ("name", "show", "typing", "subject", "member-count", "encryption-state", "encryption-reason",
                     "avatar", "joined", "join-error", "is-request", "new-devices", "muted-until", "pinned",
                     "encryptable", "our-role"):
            self._chat_handlers.append((chat, chat.connect("notify::" + prop, self._on_chat_changed)))
        acc = self.core.accounts.get(chat.account_id)
        if acc is not None:
            self._chat_handlers.append((acc, acc.connect("notify::state", self._on_chat_changed)))
        self._update_header()
        self._update_banner()
        self._update_menu()
        self._update_call_buttons()
        is_group = chat.type == "groupchat"
        self.members_button.set_visible(is_group)
        self.invite_button.set_visible(is_group and not self.window.narrow)
        self.split.set_show_sidebar(is_group and self.settings["ui.members_panel"] and not self.window.narrow)
        self.members.set_chat(chat if is_group else None)
        self.composer.set_chat(chat)
        self._refresh_scheduled()
        self.search_button.set_active(False)
        self._set_stack_immediate("messages")
        self._prepare_animate_in()
        widgets.run(self, self._open(chat, seq), error=_("Could not load messages"))

    def _refresh_scheduled(self) -> None:
        import datetime as _dt

        while (ch := self.scheduled_box.get_first_child()) is not None:
            self.scheduled_box.remove(ch)
        if self.chat is None or not hasattr(self.core, "messaging") or not hasattr(self.core.messaging, "scheduled_for"):
            self.scheduled_box.set_visible(False)
            return
        items = self.core.messaging.scheduled_for(self.chat.id)
        if not items:
            self.scheduled_box.set_visible(False)
            return
        for item in items:
            btn = Gtk.Button(css_classes=["flat", "scheduled-bubble"], halign=Gtk.Align.END,
                             tooltip_text=_("Click to edit, send now, or delete"))
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            hdr = Gtk.Box(spacing=5)
            hdr.append(Gtk.Image(icon_name="alarm-symbolic", pixel_size=12))
            when = _dt.datetime.fromtimestamp(item["send_at"] / 1000).strftime("%b %d, %H:%M")
            hdr.append(Gtk.Label(label=_("Scheduled · %s") % when, xalign=0, css_classes=["caption", "dim-label"]))
            if item.get("silent"):
                hdr.append(Gtk.Image(icon_name="notifications-disabled-symbolic", pixel_size=12,
                                     tooltip_text=_("Sent silently")))
            col.append(hdr)
            txt = Gtk.Label(label=item.get("text", ""), xalign=0, wrap=True, max_width_chars=60,
                            css_classes=["message-text"])
            txt.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            col.append(txt)
            btn.set_child(col)
            btn.connect("clicked", lambda _b, it=item: self.composer.edit_scheduled_dialog(it))
            self.scheduled_box.append(btn)
        self.scheduled_box.set_visible(True)

    def _trim_old_ml(self, ml) -> bool:
        if hasattr(self, "ml") and ml is not self.ml:
            model = self.list.get_model() if hasattr(self, "list") else None
            if model is not None and hasattr(model, "get_model") and model.get_model() is ml.store:
                return False
            ml.trim(KEEP_MESSAGES)
        return False

    def _prewarm_render(self, store, lo: int, hi: int) -> None:
        if lo >= hi:
            return
        large_emoji = bool(self.settings["appearance.large_emoji"])
        others_md = bool(self.settings["chats.markdown_others"])
        nicks = None
        for i in range(lo, hi):
            m = store.get_item(i)
            if m is None or m.retracted or m.kind in ("status", "call") or m.extra.get("decrypt_error"):
                continue
            body = m.body
            if not body or len(body) > 4000 or not body.strip():
                continue
            if large_emoji and emoji_only(body):
                continue
            if m.kind == "me":
                body = "%s %s" % (self.display_name(m), body[4:])
            if "@" in body and nicks is None:
                nicks = self.mention_names()
            render.parsed(m.id, body, m.is_markdown, nicks if "@" in body else (), others_md)

    async def _open(self, chat: ChatItem, seq: int) -> None:
        try:
            ml = await self.core.chats.open_messages(chat)
            if not hasattr(self, "list") or chat is not self.chat or seq != self._open_seq:
                return
            self.ml = ml
            store = ml.store
            n_items = store.get_n_items()
            self.first_unread_id = 0
            unread_idx = -1
            if chat.unread and n_items:
                last_read = chat.last_read_id
                for i in range(n_items):
                    m = store.get_item(i)
                    if m.id > last_read and not m.outgoing and m.kind != "status":
                        self.first_unread_id = m.id
                        unread_idx = i
                        break
            # connect before set_model: the list view's own items-changed handler binds the row, and it must find
            # the new id in _animate_ids already
            self._chat_handlers.append((store, store.connect("items-changed", self._on_items_changed)))
            self._view_store = Gio.ListStore(item_type=MessageItem)
            self._reset_view_window(
                at_end=(unread_idx < 0),
                center=unread_idx if unread_idx >= 0 else None,
            )
            model = Gtk.NoSelection.new(self._view_store)
            self._chat_handlers.append((ml, ml.connect("notify::loading", lambda *_: self.loading_spinner.set_visible(
                ml.loading))))
            self._update_empty(immediate=True)
            self.list.set_model(model)
            prev_ml = getattr(self, "_pending_trim_ml", None)
            self._pending_trim_ml = None
            if prev_ml is not None and prev_ml is not ml:
                GLib.idle_add(self._trim_old_ml, prev_ml)
            if unread_idx >= 0:
                self._stick = False
                self.list.scroll_to(unread_idx - self._view_offset, Gtk.ListScrollFlags.NONE, None)
            else:
                self._stick = True
                self.scroll_to_bottom(force=True)
            self.core.set_active_chat(chat)
            self._animate_in(seq)
            if n_items < 30 and ml.has_older:
                if n_items == 0 or not self._chat_animations_enabled():
                    await self._load_older()
                else:
                    self._load_older_timer = GLib.timeout_add(260, self._deferred_load_older, chat, seq)
        except Exception:
            if hasattr(self, "reveal") and chat is self.chat and seq == self._open_seq:
                self.reveal.set_reveal_child(True)
            raise

    def _deferred_load_older(self, chat: ChatItem, seq: int) -> bool:
        self._load_older_timer = 0
        if hasattr(self, "ml") and chat is self.chat and seq == self._open_seq and self.ml is not None and \
                len(self.ml) < 30 and self.ml.has_older and not self._loading_older:
            widgets.run(self, self._load_older())
        return False

    def _detach(self) -> None:
        self._cancel_scroll_timers()
        if getattr(self, "_reveal_idle", 0):
            GLib.source_remove(self._reveal_idle)
            self._reveal_idle = 0
        if getattr(self, "_load_older_timer", 0):
            GLib.source_remove(self._load_older_timer)
            self._load_older_timer = 0
        self._cancel_prewarm()
        if getattr(self, "_highlight_timer", 0):
            GLib.source_remove(self._highlight_timer)
            self._highlight_timer = 0
        if getattr(self, "_search_timer", 0):
            GLib.source_remove(self._search_timer)
            self._search_timer = 0
        if getattr(self, "_search_fill_idle", 0):
            GLib.source_remove(self._search_fill_idle)
            self._search_fill_idle = 0
        for obj, h in self._chat_handlers:
            if GObject.signal_handler_is_connected(obj, h):
                obj.disconnect(h)
        self._chat_handlers = []
        if self.chat is not None:
            self.composer.save_draft()

    # ------------------------------------------------------------------ rows
    def _setup_row(self, _f, item: Gtk.ListItem) -> None:
        item.set_activatable(False)
        item.set_selectable(False)
        if hasattr(item, "set_focusable"):
            item.set_focusable(False)
        widgets.setup_row(item, MessageRow(self))

    def _bind_row(self, _f, item: Gtk.ListItem) -> None:
        row: MessageRow = item.get_child()
        msg: MessageItem = item.get_item()
        pos = item.get_position()
        if self.ml is not None and pos != Gtk.INVALID_LIST_POSITION:
            abs_pos = self._view_offset + pos if self._view_store is not None else pos
            prev = self.ml.store.get_item(abs_pos - 1) if abs_pos > 0 else None
        else:
            prev = self.previous(msg)
        row.bind(msg, prev)
        self.rows[msg.id] = row
        if msg.id in self._animate_ids:
            self._animate_ids.discard(msg.id)
            row.animate_in()

    def _unbind_row(self, _f, item: Gtk.ListItem) -> None:
        row: MessageRow = item.get_child()
        if getattr(self, "_hover_row", None) is row:
            self._hide_hover_bar()
        if row.msg is not None and self.rows.get(row.msg.id) is row:
            del self.rows[row.msg.id]
        row.unbind()

    # ------------------------------------------------------------------ view window & prewarm
    def _window_size(self) -> int:
        if self.settings["appearance.layout"] == "compact":
            return VIEW_WINDOW_COMPACT
        return VIEW_WINDOW

    def _window_step(self) -> int:
        return self._window_size() // 2

    def _cancel_prewarm(self) -> None:
        if getattr(self, "_prewarm_idle", 0):
            GLib.source_remove(self._prewarm_idle)
            self._prewarm_idle = 0
        self._prewarm_indices = []
        self._prewarm_images = 0

    def _schedule_prewarm(self, *, prefetch: bool = False) -> None:
        self._cancel_prewarm()
        if self.ml is None or self._view_store is None or self.chat is None:
            return
        n = self.ml.store.get_n_items()
        start = self._view_offset
        end = start + self._view_store.get_n_items()
        # Interleave outward from the active window edges so imminent rows warm first.
        indices: list[int] = []
        for d in range(1, PREWARM_RADIUS + 1):
            if start - d >= 0:
                indices.append(start - d)
            if end - 1 + d < n:
                indices.append(end - 1 + d)
        if indices:
            self._prewarm_indices = indices
            self._prewarm_images = 0
            self._prewarm_idle = GLib.idle_add(self._run_prewarm_batch, priority=GLib.PRIORITY_LOW)
        if prefetch and not self._stick and start < self._window_step() and self.ml.has_older and not self._loading_older:
            widgets.run(self, self._load_older(shift_up=False))

    def _run_prewarm_batch(self) -> bool:
        if self.ml is None or self.chat is None or not self._prewarm_indices:
            self._prewarm_idle = 0
            return False
        store = self.ml.store
        n = store.get_n_items()
        large_emoji = bool(self.settings["appearance.large_emoji"])
        others_md = bool(self.settings["chats.markdown_others"])
        nicks = None
        batch = self._prewarm_indices[:PREWARM_BATCH]
        del self._prewarm_indices[:PREWARM_BATCH]
        for i in batch:
            if i < 0 or i >= n:
                continue
            m = store.get_item(i)
            if m is None or m.retracted or m.kind in ("status", "call") or m.extra.get("decrypt_error"):
                continue
            body = m.body
            if body and len(body) <= 4000 and body.strip() and not (large_emoji and emoji_only(body)):
                if m.kind == "me":
                    body = "%s %s" % (self.display_name(m), body[4:])
                if "@" in body and nicks is None:
                    nicks = self.mention_names()
                render.parsed(m.id, body, m.is_markdown, nicks if "@" in body else (), others_md)
            if m.attachments and self._prewarm_images < PREWARM_MAX_IMAGES:
                for att in m.attachments:
                    if self._prewarm_images >= PREWARM_MAX_IMAGES:
                        break
                    thumb = att.thumbnail if att.thumbnail and os.path.exists(att.thumbnail) else ""
                    if att.is_image:
                        img_path = thumb or (att.local_path if att.local_path and os.path.exists(att.local_path) else "")
                    elif thumb:
                        img_path = thumb
                    else:
                        img_path = ""
                    if img_path and widgets.cached_texture(img_path, widgets.IMAGE_PIXELS) is None:
                        self._prewarm_images += 1
                        widgets.texture_async(img_path, widgets.IMAGE_PIXELS, lambda _t: None)
        if self._prewarm_indices:
            return True
        self._prewarm_idle = 0
        return False

    def _at_tail(self) -> bool:
        if self.ml is None or self._view_store is None:
            return True
        return self._view_offset + self._view_store.get_n_items() >= self.ml.store.get_n_items()

    def _reset_view_window(self, *, at_end: bool = False, center: int | None = None,
                           limit: int | None = None) -> None:
        if self.ml is None or self._view_store is None:
            return
        store = self.ml.store
        n = store.get_n_items()
        win_size = self._window_size()
        cap = min(win_size, max(1, limit if limit is not None else win_size))
        if n <= cap:
            start, end = 0, n
        elif at_end or center is None:
            end = n
            start = n - cap
        else:
            start = max(0, min(n - cap, center - cap // 2))
            end = start + cap
        self._view_offset = start
        items = [store.get_item(i) for i in range(start, end)]
        self._view_store.splice(0, self._view_store.get_n_items(), items)
        self._schedule_prewarm(prefetch=False)

    def _cancel_kinetic(self) -> None:
        if hasattr(self, "scroller") and self.scroller.get_kinetic_scrolling():
            self.scroller.set_kinetic_scrolling(False)
            self.scroller.set_kinetic_scrolling(True)

    def _shift_window_up(self) -> bool:
        if self.ml is None or self._view_store is None or self._view_offset <= 0:
            return False
        self._cancel_kinetic()
        store = self.ml.store
        win_size = self._window_size()
        take = min(self._window_step(), self._view_offset)
        new_offset = self._view_offset - take
        cur_len = self._view_store.get_n_items()
        drop = max(0, cur_len + take - win_size)
        if drop:
            self._view_store.splice(cur_len - drop, drop, [])
        self._view_offset = new_offset
        items = [store.get_item(i) for i in range(new_offset, new_offset + take)]
        self._view_store.splice(0, 0, items)
        self._schedule_prewarm(prefetch=True)
        return True

    def _shift_window_down(self) -> bool:
        if self.ml is None or self._view_store is None:
            return False
        store = self.ml.store
        n = store.get_n_items()
        cur_len = self._view_store.get_n_items()
        cur_end = self._view_offset + cur_len
        win_size = self._window_size()
        take = min(self._window_step(), n - cur_end)
        if take <= 0:
            return False
        self._cancel_kinetic()
        drop = max(0, cur_len + take - win_size)
        if drop:
            self._view_offset += drop
            self._view_store.splice(0, drop, [])
        items = [store.get_item(i) for i in range(cur_end, cur_end + take)]
        self._view_store.splice(self._view_store.get_n_items(), 0, items)
        self._schedule_prewarm(prefetch=False)
        return True

    def _sync_view_window(self, store, pos: int, removed: int, added: int) -> None:
        vs = self._view_store
        if vs is None:
            return
        old_len = vs.get_n_items()
        n = store.get_n_items()
        win_size = self._window_size()
        # Case 1: older history prepended at index 0. Keep the current viewport stable by shifting
        # _view_offset; _shift_window_up() pulls those rows in only when the user hits the top wall.
        if removed == 0 and added > 0 and pos == 0 and pos + added < n:
            self._view_offset += added
            return
        # Case 2: new message(s) appended at the end
        if removed == 0 and added > 0 and pos + added == n:
            if self._view_offset + old_len == pos:
                vs.splice(old_len, 0, [store.get_item(i) for i in range(pos, pos + added)])
                extra = vs.get_n_items() - win_size
                if extra > 0:
                    self._view_offset += extra
                    vs.splice(0, extra, [])
            return
        # Case 3: strictly before or after the window
        if pos + removed <= self._view_offset:
            self._view_offset = max(0, self._view_offset + added - removed)
            return
        if pos >= self._view_offset + old_len:
            return
        # Case 4: single removal inside window
        if removed == 1 and added == 0 and self._view_offset <= pos < self._view_offset + old_len:
            vs.remove(pos - self._view_offset)
            return
        # Fallback: resync window around current offset
        start = max(0, min(self._view_offset, max(0, n - win_size)))
        end = min(n, start + win_size)
        self._view_offset = start
        vs.splice(0, vs.get_n_items(), [store.get_item(i) for i in range(start, end)])

    def _on_items_changed(self, store, pos: int, removed: int, added: int) -> None:
        if not hasattr(self, "rows"):
            return
        # the message after an insertion may now continue a group, or need its date separator
        nxt = store.get_item(pos + added) if pos + added < store.get_n_items() else None
        if nxt is not None and nxt.id in self.rows:
            self.rows[nxt.id]._changed()
        self._update_empty()
        self._sync_view_window(store, pos, removed, added)
        if added and pos + added == store.get_n_items():
            newest = store.get_item(store.get_n_items() - 1)
            if (newest is not None and newest.outgoing) or self._at_bottom():
                self._stick = True
            if self._stick:
                # Protect _stick immediately before GTK's layout pass measures the newly added row
                self._auto_until = max(self._auto_until, GLib.get_monotonic_time() + 600_000)
                if self._unstick_source:
                    GLib.source_remove(self._unstick_source)
                    self._unstick_source = 0
                # a message sent or received while the list follows the bottom slides up into place
                if added <= 3 and newest is not None and self.settings["appearance.message_animations"]:
                    row = self.rows.get(newest.id)
                    if row is not None:          # the list view already bound it
                        row.animate_in()
                    else:
                        self._animate_ids.add(newest.id)
                self._queue_scroll_to_bottom()
            else:
                self._animate_ids.clear()
                self._set_jump(True)
                if newest is not None and not newest.outgoing and newest.kind != "status":
                    self._set_new_msg_pill(self._unseen_below + added)

    def _set_stack_immediate(self, name: str) -> None:
        if self.stack.get_visible_child_name() == name:
            return
        old_type = self.stack.get_transition_type()
        self.stack.set_transition_type(Gtk.StackTransitionType.NONE)
        self.stack.set_visible_child_name(name)
        self.stack.set_transition_type(old_type)

    def _update_empty(self, immediate: bool = False) -> None:
        if self.stack.get_visible_child_name() == "results":
            return
        empty = self.ml is not None and len(self.ml) == 0 and not self.ml.has_older
        name = "empty" if empty else "messages"
        if immediate:
            self._set_stack_immediate(name)
        else:
            self.stack.set_visible_child_name(name)

    # ------------------------------------------------------------------ scrolling
    def _at_bottom(self) -> bool:
        return self._at_tail() and self.vadj.get_value() + self.vadj.get_page_size() >= self.vadj.get_upper() - 40

    def _layout_changing(self) -> None:
        """A message row is being rebuilt.  Clearing and refilling it changes its measured height, and the list
        moves the view while it re-measures; that must not count as the user scrolling away from the bottom."""
        self._layout_until = GLib.get_monotonic_time() + 250_000

    def _mark_user_scroll(self) -> None:
        self._user_scroll_until = GLib.get_monotonic_time() + 600_000
        self._auto_until = 0
        self._layout_until = 0
        if getattr(self, "_scroll_idle", 0):
            GLib.source_remove(self._scroll_idle)
            self._scroll_idle = 0
        if getattr(self, "_settle_idle", 0):
            GLib.source_remove(self._settle_idle)
            self._settle_idle = 0
        for sid in getattr(self, "_settle_sources", ()):
            GLib.source_remove(sid)
        self._settle_sources = []

    def _on_user_wheel(self, _ctrl, _dx: float, dy: float) -> bool:
        if dy < 0:
            self._mark_user_scroll()
        return False

    def _on_scrolled(self, adj) -> None:
        # Only the user scrolling up lets go of the bottom.  The list moves the view by itself too, while it
        # measures a message (its estimated height first, then the real one), or a row is rebuilt (a receipt, a
        # reaction): that must not unstick it.  So a move up is only believed when the user actually scrolled
        # or after layout has completely settled with no upper/page_size change.
        if not hasattr(self, "vadj"):
            return
        self._hide_hover_bar()
        value = adj.get_value()
        upper = adj.get_upper()
        page_size = adj.get_page_size()
        previous = self._last_value
        upper_changed = abs(upper - self._last_upper) > 0.5 or abs(page_size - self._last_page_size) > 0.5
        self._last_value = value
        self._last_upper = upper
        self._last_page_size = page_size
        now = GLib.get_monotonic_time()
        if self._at_bottom():
            self._stick = True
            self._set_new_msg_pill(0)
            if self._unstick_source:
                GLib.source_remove(self._unstick_source)
                self._unstick_source = 0
        elif now <= self._user_scroll_until and not self._programmatic_scroll and value < previous - 1:
            was_stuck = self._stick
            self._stick = False
            self._animate_ids.clear()
            if self._unstick_source:
                GLib.source_remove(self._unstick_source)
                self._unstick_source = 0
            if was_stuck:
                self._schedule_prewarm(prefetch=False)
        elif self._stick and (now <= self._layout_until or now <= self._auto_until or upper_changed):
            if self._unstick_source:
                GLib.source_remove(self._unstick_source)
                self._unstick_source = 0
            self._queue_settle_bottom()
        elif not self._programmatic_scroll and value < previous - 1 and now > self._auto_until and \
                now > self._layout_until and not self._unstick_source:
            # One check at a time: this runs for every pixel of a smooth scroll, and it used to queue a
            # timer per event, all of them asking the same question.
            self._unstick_source = GLib.timeout_add(120, self._maybe_unstick)
        self._set_jump(not self._stick)
        if self._stick and self.chat is not None and self.chat.unread and self.core.window_focused:
            key = (self.chat.id, self.chat.unread)
            if self._mark_read_key != key:
                self._mark_read_key = key
                self.core.set_active_chat(self.chat)
        # Only shift the sliding window when the user actually scrolls up into the top wall
        # (never during initial chat-open settle) or reaches the bottom wall.
        if (not self._stick and upper > page_size and value <= 2.0 and now > self._auto_until
                and (now <= self._user_scroll_until or value < previous - 0.5) and self.ml is not None):
            if not self._shift_window_up() and self.ml.has_older and not self._loading_older:
                self._cancel_kinetic()
                widgets.run(self, self._load_older(shift_up=True))
        elif not self._at_tail() and upper > page_size and value + page_size >= upper - 2.0:
            self._shift_window_down()

    def _set_jump(self, visible: bool) -> None:
        if visible != self._jump_visible:
            self._jump_visible = visible
            self.jump_button.set_visible(visible)

    def _set_new_msg_pill(self, count: int) -> None:
        self._unseen_below = max(0, count)
        if not hasattr(self, "new_msg_revealer"):
            return
        if self._unseen_below > 0:
            text = _("New message") if self._unseen_below == 1 else ngettext(
                "%d new message", "%d new messages", self._unseen_below) % self._unseen_below
            self.new_msg_label.set_text(text)
            self.new_msg_revealer.set_reveal_child(True)
        else:
            self.new_msg_revealer.set_reveal_child(False)

    def _on_new_msg_pill_clicked(self, *_a) -> None:
        self._set_new_msg_pill(0)
        self.scroll_to_bottom(force=True)

    def _maybe_unstick(self) -> bool:
        """The view stayed above the bottom: the user scrolled there.  Not while a row is being measured, though."""
        self._unstick_source = 0
        if not hasattr(self, "vadj") or self.get_root() is None:  # the window was let go while pending
            return False
        now = GLib.get_monotonic_time()
        if not self._at_bottom() and now > self._auto_until and now > self._layout_until:
            self._stick = False
            self._animate_ids.clear()
            self._set_jump(True)
        return False

    def _set_vadj(self, target: float) -> None:
        if abs(self.vadj.get_value() - target) <= 0.5:
            return
        self._programmatic_scroll = True
        try:
            self.vadj.set_value(target)
        finally:
            self._programmatic_scroll = False

    def _on_upper(self, *_a) -> None:
        if not hasattr(self, "vadj"):
            return
        self._last_upper = self.vadj.get_upper()
        self._last_page_size = self.vadj.get_page_size()
        self._layout_until = max(self._layout_until, GLib.get_monotonic_time() + 400_000)
        if self._stick:
            if self._unstick_source:
                GLib.source_remove(self._unstick_source)
                self._unstick_source = 0
            target = max(0.0, self.vadj.get_upper() - self.vadj.get_page_size())
            if abs(self.vadj.get_value() - target) > 0.5:
                self._set_vadj(target)
                # notify::upper fires inside GtkListView::size_allocate where GTK may drop a nested
                # queue_allocate; also settle on idle so the final frame always commits flush at bottom.
                self._queue_settle_bottom()
        else:
            self._set_jump(not self._at_bottom())

    def _cancel_scroll_timers(self) -> None:
        if getattr(self, "_scroll_idle", 0):
            GLib.source_remove(self._scroll_idle)
            self._scroll_idle = 0
        if getattr(self, "_settle_idle", 0):
            GLib.source_remove(self._settle_idle)
            self._settle_idle = 0
        if getattr(self, "_unstick_source", 0):
            GLib.source_remove(self._unstick_source)
            self._unstick_source = 0
        for sid in getattr(self, "_settle_sources", ()):
            GLib.source_remove(sid)
        self._settle_sources = []

    def _queue_scroll_to_bottom(self) -> None:
        if not self._scroll_idle:
            self._scroll_idle = GLib.idle_add(self.scroll_to_bottom, priority=GLib.PRIORITY_HIGH_IDLE + 15)

    def _queue_settle_bottom(self) -> None:
        if not getattr(self, "_settle_idle", 0):
            # Run after GTK layout (HIGH_IDLE + 10) and before paint (HIGH_IDLE + 20) so frames
            # never render clipped and snap on the next frame.
            self._settle_idle = GLib.idle_add(self._run_settle_idle, priority=GLib.PRIORITY_HIGH_IDLE + 15)

    def _run_settle_idle(self) -> bool:
        self._settle_idle = 0
        return self._settle_bottom()

    def _scroll_list_to_bottom_if_needed(self) -> None:
        if self.ml is None:
            return
        if not self._at_tail():
            self._reset_view_window(at_end=True)
        store = self._view_store if self._view_store is not None else self.ml.store
        n = store.get_n_items()
        if not n:
            return
        newest = store.get_item(n - 1)
        if newest is not None and (self.vadj.get_upper() <= 0 or newest.id not in self.rows or not self._at_bottom()):
            self.list.scroll_to(n - 1, Gtk.ListScrollFlags.NONE, None)

    def scroll_to_bottom(self, force: bool = False) -> bool:
        self._scroll_idle = 0
        if not hasattr(self, "vadj"):
            return False
        self._cancel_scroll_timers()
        self._stick = True
        self._set_new_msg_pill(0)
        self._auto_until = GLib.get_monotonic_time() + 600_000     # covers 240ms animation + measurement settle
        if not self._at_tail():
            self._reset_view_window(at_end=True)
        target = max(0.0, self.vadj.get_upper() - self.vadj.get_page_size())
        # Set vadj BEFORE list.scroll_to: in GTK 4, vadj.set_value() fires adjustment_value_changed_cb which
        # cancels a pending GtkListBase scroll_to anchor if called afterward.
        self._set_vadj(target)
        self._scroll_list_to_bottom_if_needed()
        self._set_jump(False)
        self._queue_settle_bottom()
        # One final post-animation settle check instead of 60ms/180ms mid-animation snaps
        self._settle_sources.append(GLib.timeout_add(400, self._settle_bottom))
        return False

    def _settle_bottom(self) -> bool:
        src = GLib.main_current_source()
        if src is not None:
            sid = src.get_id()
            if sid in getattr(self, "_settle_sources", ()):
                self._settle_sources.remove(sid)
        if getattr(self, "_stick", False) and hasattr(self, "vadj"):
            target = max(0.0, self.vadj.get_upper() - self.vadj.get_page_size())
            if abs(self.vadj.get_value() - target) > 0.5:
                self._layout_until = max(self._layout_until, GLib.get_monotonic_time() + 300_000)
                self._set_vadj(target)
            self._scroll_list_to_bottom_if_needed()
            self._set_jump(False)
        return False

    def _scroll_to_index(self, idx: int, focus: bool = True) -> bool:
        if idx >= 0 and hasattr(self, "list"):
            self._stick = False
            if self._view_store is not None:
                if not (self._view_offset <= idx < self._view_offset + self._view_store.get_n_items()):
                    self._reset_view_window(center=idx)
                idx -= self._view_offset
            self.list.scroll_to(idx, Gtk.ListScrollFlags.FOCUS if focus else Gtk.ListScrollFlags.NONE, None)
        return False

    async def _load_older(self, shift_up: bool = False) -> None:
        if self._loading_older or self.chat is None:
            return
        self._loading_older = True
        was_stuck = self._stick
        loaded = 0
        chat = self.chat
        try:
            loaded = await self.core.chats.load_older(chat) or 0
            if hasattr(self, "stack") and chat is self.chat:
                self._update_empty()
                if was_stuck and self._stick:
                    self.scroll_to_bottom(force=True)
        finally:
            if hasattr(self, "_loading_older"):
                self._loading_older = False
        if hasattr(self, "stack") and chat is self.chat and not self._stick:
            if shift_up and loaded:
                self._shift_window_up()
            else:
                self._schedule_prewarm(prefetch=False)

    # ================================================================== header, banner, menu
    HEADER_PROPS = {"name", "show", "typing", "subject", "member-count", "avatar", "encryption-state",
                    "encryption-reason", "joined", "join-error"}
    BANNER_PROPS = {"is-request", "encryption-state", "encryption-reason", "joined", "join-error", "new-devices",
                    "encryptable", "state"}          # "state" is the account's connection state
    MENU_PROPS = {"pinned", "muted-until", "name", "type", "our-role"}

    def _on_chat_changed(self, _obj, pspec=None) -> None:
        """Update only what the property that changed feeds.  Rebuilding the banner and the menu on every chat
        state (someone typing, presence) made the message list move under the pointer."""
        name = pspec.name if pspec is not None else ""
        if not name or name in self.HEADER_PROPS:
            self._update_header()
        if name == "show":
            self._update_call_buttons()        # a device came or went: maybe one that takes calls
        if not name or name in self.BANNER_PROPS:
            self._update_banner()
        if not name or name in self.MENU_PROPS:
            self._update_menu()

    def _update_header(self) -> None:
        chat = self.chat
        if chat is None:
            return
        self.title_label.set_text(chat.name or chat.jid)
        group = chat.type == "groupchat"
        if chat.typing and self.settings["chats.show_typing"]:
            sub = _("%s is typing…") % chat.typing if "," not in chat.typing else _("%s are typing…") % chat.typing
        elif group:
            if not chat.joined:
                sub = chat.join_error or _("Not joined")
            elif chat.subject:
                sub = chat.subject.partition("\n")[0].rstrip("\r")
            else:
                sub = ngettext("%d member", "%d members", chat.member_count) % chat.member_count
        else:
            contact = self.core.contacts.get(chat.account_id, chat.jid)
            if contact is not None and contact.show == "offline" and contact.last_seen:
                sub = _("Last seen %s") % widgets.relative_seen(contact.last_seen)
            elif contact is not None:
                sub = widgets.presence_text(contact.show, contact.status)
            else:
                sub = chat.jid
        accounts = self.core.accounts
        n_accounts = accounts.store.get_n_items() if hasattr(accounts, "store") else len(accounts.list())
        if n_accounts > 1:
            acc = accounts.get(chat.account_id)
            if acc is not None:
                sub = "%s · %s" % (sub, acc.display_name)
        self.subtitle_label.set_text(sub)
        self.subtitle_label.set_tooltip_text(chat.subject if group and chat.subject else None)
        self.title_avatar.update(chat.name or chat.jid, chat.avatar, None if group else chat.show)
        icon, css = ENC_ICONS.get(chat.encryption_state or "omemo", ENC_ICONS["omemo"])
        self.enc_button.set_icon_name(icon)
        for c in ("trust-undecided", "trust-distrusted", "lock-off"):
            self.enc_button.remove_css_class(c)
        if css:
            self.enc_button.add_css_class(css)
        title = _(ENC_TITLES.get(chat.encryption_state or "omemo", "Encryption"))
        self.enc_button.set_tooltip_text("%s%s" % (title, ("\n" + chat.encryption_reason)
                                                   if chat.encryption_reason else ""))
        e2e = getattr(self.core, "e2e", None)
        meth = e2e.method(chat) if e2e is not None else "omemo"
        enc_cls = "enc-plain" if (meth == "none" or chat.encryption_state == "plain") else (
            "enc-pq" if meth == "pq" else "enc-omemo"
        )
        self.composer.set_encryption_class(enc_cls)
        self.resync_button.set_sensitive(chat is not None)

    def _update_banner(self) -> None:
        chat = self.chat
        widgets.clear(self.banner_buttons)
        if chat is None:
            self.banner.set_reveal_child(False)
            return
        acc = self.core.accounts.get(chat.account_id)

        def show(icon: str, text: str, buttons: list[tuple[str, callable, str]]) -> None:
            self.banner_icon.set_from_icon_name(icon)
            self.banner_label.set_text(text)
            for label, cb, style_ in buttons:
                b = Gtk.Button(label=label, css_classes=[style_] if style_ else [])
                b.connect("clicked", lambda *_a, cb=cb: cb())
                self.banner_buttons.append(b)
            self.banner.set_reveal_child(True)

        if chat.is_request:
            text = _("%s is not in your contacts. Messages from strangers can be spam.") % (chat.name or chat.jid)
            req = self.core.requests.find(chat.account_id, chat.jid)
            enc = getattr(req, "encryption", "") if req is not None else ""
            if not enc and self.ml is not None:
                n = self.ml.store.get_n_items()
                for i in range(n - 1, -1, -1):
                    m = self.ml.store.get_item(i)
                    if m is not None and not m.outgoing and m.encryption in ("omemo", "omemo2"):
                        enc = m.encryption
                        break
            if enc == "omemo2":
                text += _(" · OMEMO 2 (pre-quantum)")
            elif enc == "omemo":
                text += _(" · OMEMO (pre-quantum)")
            show("dialog-question-symbolic", text,
                 [(_("Block"), self._block_request, "destructive-action"),
                  (_("Accept"), self._accept_request, "suggested-action")])
        elif acc is not None and acc.state != "online":
            text = {"connecting": _("Connecting…"), "error": acc.error or _("Not connected"),
                    "locked": _("Enter your password to connect.")}.get(acc.state, _("You are offline."))
            if acc.state != "locked":
                text = "%s %s" % (text.rstrip(".") + ".", _("Messages you write are sent when you are back online."))
            show("network-offline-symbolic", text,
                 [(_("Connect"), lambda: widgets.run(self, self.core.connect_account(acc)), "")]
                 if acc.state in ("offline", "error") and acc.enabled else [])
        elif chat.type == "groupchat" and not chat.joined:
            show("dialog-warning-symbolic", chat.join_error or _("You are not in this group right now"),
                 [(_("Join"), self._rejoin, "suggested-action")])
        elif chat.encryption_state == "blocked" and self.core.omemo is None and \
                self.core.e2e.method(chat) == "omemo":
            show("ward-shield-warning-symbolic", _("Encryption support is not installed yet, so messages can't be "
                                                   "sent encrypted."),
                 [(_("Send unencrypted"), lambda: self._set_encryption("off"), ""),
                  (_("Install"), lambda: self.window.app.install_encryption(), "suggested-action")])
        elif chat.encryption_state == "blocked":
            buttons = [(_("Devices"), self.show_devices, "")]
            if chat.type != "groupchat" or chat.encryptable:
                buttons.append((_("Send unencrypted"), lambda: self._set_encryption("off"), "destructive-action"))
            else:
                buttons = [(_("Turn off encryption"), lambda: self._set_encryption("off"), "")]
            show("ward-shield-warning-symbolic", chat.encryption_reason, buttons)
        elif chat.new_devices:
            show("ward-shield-warning-symbolic",
                 ngettext("%(name)s has a new device. Check it if you want to be sure who reads your messages.",
                          "%(name)s has %(n)d new devices. Check them if you want to be sure who reads your messages.",
                          chat.new_devices) % {"name": chat.name or chat.jid, "n": chat.new_devices},
                 [(_("Review"), self.show_devices, "suggested-action")])
        else:
            self.banner.set_reveal_child(False)

    def _update_menu(self) -> None:
        chat = self.chat
        if chat is None:
            return
        menu = Gio.Menu()
        sec = Gio.Menu()
        sec.append(_("Details"), "chat.details")
        sec.append(_("Search"), "chat.search")
        if chat.type == "groupchat":
            sec.append(_("Invite…"), "chat.invite")
        menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append(_("Unpin") if chat.pinned else _("Pin"), "chat.pin")
        if chat.muted(GLib.get_real_time() // 1000):
            sec.append(_("Unmute"), "chat.unmute")
        else:
            mute = Gio.Menu()
            mute.append(_("For an hour"), "chat.mute-hour")
            mute.append(_("For a day"), "chat.mute-day")
            mute.append(_("Until I unmute"), "chat.mute")
            sec.append_submenu(_("Mute"), mute)
        sec.append(_("Unarchive") if chat.archived else _("Archive"), "chat.archive")
        menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append(_("Clear history…"), "chat.clear")
        if chat.type == "groupchat":
            sec.append(_("Leave group"), "chat.leave")
        else:
            sec.append(_("Close chat"), "chat.close")
        menu.append_section(None, sec)
        self.menu_button.set_menu_model(menu)

    # ------------------------------------------------------------------ encryption popover
    def _fill_encryption_popover(self) -> None:
        chat = self.chat
        if chat is None:
            return
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_start=12, margin_end=12,
                      margin_top=12, margin_bottom=12)
        box.set_size_request(300, -1)
        state = chat.encryption_state or "omemo"
        title = Gtk.Label(label=_(ENC_TITLES.get(state, "Encryption")), xalign=0, css_classes=["heading"])
        box.append(title)
        if chat.encryption_reason:
            box.append(widgets.label(chat.encryption_reason, ["dim-label"], wrap=True))
        elif state in ("pq", "omemo", "pgp"):
            box.append(widgets.label(_("Only the people in this chat can read the messages, not the servers."),
                                     ["dim-label"], wrap=True))
        from types import SimpleNamespace
        default_chat = SimpleNamespace(
            account_id=chat.account_id,
            jid=chat.jid,
            type=chat.type,
            name=chat.name,
            encryptable=chat.encryptable,
            encryption="default",
        )
        eff = self.core.e2e.effective_protocol(default_chat)
        eff_label = {
            "pq": _("Ward PQ"),
            "omemo2": _("OMEMO 2"),
            "omemo-legacy": _("OMEMO (legacy)"),
            "pgp": _("GPG/PGP"),
        }.get(eff, _("Off"))
        choices = [("default", _("Default (Auto — %s)") % eff_label)]
        pq = getattr(self.core, "pq", None)
        if (pq is not None and pq.available) or chat.encryption == "pq":
            choices.append(("pq", _("Ward PQ")))
        omemo = self.core.omemo
        if (omemo is not None and omemo.available) or chat.encryption == "omemo2":
            choices.append(("omemo2", _("OMEMO 2")))
        if (omemo is not None and omemo.available and omemo.legacy_enabled) or \
                chat.encryption in ("omemo", "omemo-legacy"):
            choices.append(("omemo-legacy", _("OMEMO (legacy)")))
        if self.core.pgp is not None and self.core.pgp.enabled and chat.type == "chat":
            choices.append(("pgp", _("GPG/PGP")))
        choices.append(("off", _("Off")))
        group = None
        current = chat.encryption or "default"
        if current in ("omemo", "omemo-legacy"):
            current = "omemo-legacy"
        elif current in ("pqxdh", "spqr"):
            current = "pq"
        for value, label in choices:
            b = Gtk.CheckButton(label=label, active=current == value)
            if group is None:
                group = b
            else:
                b.set_group(group)
            b.connect("toggled", lambda btn, v=value: btn.get_active() and self._set_encryption(v))
            box.append(b)
        dev = Gtk.Button(label=_("Devices and keys…"), css_classes=["flat"])
        dev.connect("clicked", lambda *_: (self.enc_popover.popdown(), self.show_devices()))
        box.append(dev)
        self.enc_popover.set_child(box)

    def _set_encryption(self, value: str) -> None:
        chat = self.chat
        if chat is None or chat.encryption == value:
            return

        async def go():
            await self.core.chats.set_flags(chat, encryption=value)
            self.core.e2e.refresh(chat)
        widgets.run(self, go())

    # ================================================================== MessageRow API
    def previous(self, msg: MessageItem) -> MessageItem | None:
        return self.ml.previous(msg) if self.ml is not None else None

    def display_name(self, m: MessageItem) -> str:
        if m.outgoing and self.chat is not None and self.chat.type != "groupchat":
            return self.core.names.own_name(self.chat.account_id)
        return m.sender_name or m.sender

    def avatar_path(self, m: MessageItem) -> str:
        chat = self.chat
        if chat is None:
            return ""
        if m.outgoing:
            acc = self.core.accounts.get(chat.account_id)
            return acc.avatar if acc is not None else ""
        if chat.type == "groupchat":
            room = self.core.muc.room_of(chat)
            occ = room.by_nick.get(m.sender) if room is not None else None
            if occ is not None and occ.avatar:
                return occ.avatar
            if m.sender_jid:
                c = self.core.contacts.get(chat.account_id, m.sender_jid)
                return c.avatar if c is not None else ""
            return ""
        return chat.avatar

    def mention_names(self) -> list[str]:
        chat = self.chat
        if chat is None or chat.type != "groupchat":
            return []
        room = self.core.muc.room_of(chat)
        return list(room.by_nick) if room is not None else []

    def on_code_copy(self, _text: str) -> None:
        if self._code_toast is not None:
            self._code_toast.dismiss()
        toast = Adw.Toast(title=_("Code Copied!"), timeout=2)
        self._code_toast = toast
        toast.connect("dismissed", lambda t: setattr(self, "_code_toast", None) if getattr(
            self, "_code_toast", None) is t else None)
        self.window.toasts.add_toast(toast)

    def on_link(self, uri: str, text: str) -> bool:
        if uri.lower().startswith("xmpp:"):
            self.window.app.open_uri(uri)
            return True
        shown = text.strip()
        if shown and "." in shown and " " not in shown and shown.lower() not in uri.lower():
            # a link whose text looks like another address: ask before opening
            compat.alert(self, _("Open this link?"), _("The link text says “%(text)s” but it opens\n%(uri)s")
                         % {"text": shown, "uri": uri},
                         [("cancel", _("Cancel"), ""), ("open", _("Open"), "suggested")],
                         lambda r: r == "open" and widgets.open_uri(self, uri), default="open")
            return True
        return False

    def show_edit_history(self, m: MessageItem) -> None:
        async def go():
            rows = await self.core.db.fetchall("SELECT body, timestamp FROM message_edits WHERE message_id = ? "
                                               "ORDER BY timestamp, id", (m.id,))
            if not hasattr(self, "settings") or self.get_root() is None:
                return
            d = compat.Dialog(_("Edit history"), 460, 420)
            view = Adw.ToolbarView()
            view.add_top_bar(Adw.HeaderBar())
            lb = Gtk.ListBox(css_classes=["boxed-list"], selection_mode=Gtk.SelectionMode.NONE)
            versions = [(r["body"], r["timestamp"]) for r in rows] + [(m.body, 0)]
            for i, (body, ts) in enumerate(versions):
                row = Adw.ActionRow(title=GLib.markup_escape_text(body),
                                    subtitle=_("Current") if i == len(versions) - 1 else
                                    (widgets.day_label(ts) + " " + widgets.clock(ts, self.settings)))
                row.set_title_lines(0)
                lb.append(row)
            sc = Gtk.ScrolledWindow(vexpand=True)
            clamp = Adw.Clamp(margin_start=12, margin_end=12, margin_top=12, margin_bottom=12)
            clamp.set_child(lb)
            sc.set_child(clamp)
            view.set_content(sc)
            d.set_child(view)
            d.present(self)
        widgets.run(self, go())

    def jump_to(self, msg_id: int, ref: str = "") -> None:
        async def go():
            ml = self.ml
            chat = self.chat
            if ml is None or chat is None:
                return
            target = ml.get(msg_id) if msg_id else None
            if target is None and ref:
                target = ml.find_ref(ref)
            tries = 0
            while target is None and ml.has_older and tries < 50:
                tries += 1
                if not await self.core.chats.load_older(chat, 200):
                    break
                if not hasattr(self, "ml") or self.ml is not ml or self.chat is not chat:
                    return
                target = ml.get(msg_id) if msg_id else ml.find_ref(ref)
            if not hasattr(self, "ml") or self.ml is not ml or self.chat is not chat:
                return
            if target is None:
                compat.toast(self, _("The original message is not available"))
                return
            self.highlight(target)
        widgets.run(self, go())

    def highlight(self, target: MessageItem) -> None:
        if self._highlight_timer:
            GLib.source_remove(self._highlight_timer)
            self._highlight_timer = 0
        old = self.highlight_id
        self.highlight_id = target.id
        for mid in (old, target.id):
            if mid in self.rows:
                self.rows[mid].update_highlight()
        self._scroll_to_index(self.ml.index(target))

        def clear():
            self._highlight_timer = 0
            if hasattr(self, "rows") and getattr(self, "highlight_id", 0) == target.id:
                self.highlight_id = 0
                if target.id in self.rows:
                    self.rows[target.id].update_highlight()
            return False
        self._highlight_timer = GLib.timeout_add(2500, clear)

    def open_attachment(self, m: MessageItem, att: AttachmentItem) -> None:
        path = att.local_path if att.local_path and os.path.exists(att.local_path) else ""
        if not path:
            async def go():
                p = await self.core.files.download(self.chat, m, att)
                if p:
                    self.open_attachment(m, att)
            widgets.run(self, go(), error=_("Download failed"))
            return
        # Images open in the user's own viewer: it can zoom, pan and print, and it is the app they chose for them.
        widgets.open_file(self, path, att.mime)

    def save_attachment(self, m: MessageItem | None, att: AttachmentItem) -> None:
        """A copy wherever the user picks (downloaded first when it isn't yet)."""
        path = att.local_path
        if not path or not os.path.exists(path):
            if m is None or self.chat is None:
                return
            async def go():
                if await self.core.files.download(self.chat, m, att):
                    self.save_attachment(m, att)
            widgets.run(self, go(), error=_("Download failed"))
            return
        dialog = Gtk.FileDialog(initial_name=att.name or os.path.basename(path))

        def done(d, res):
            try:
                f = d.save_finish(res)
            except GLib.Error:
                return
            if f is not None and f.get_path():
                try:
                    shutil.copyfile(path, f.get_path())
                    compat.toast(self, _("Saved"))
                except OSError as e:
                    compat.toast(self, str(e))
        dialog.save(self.get_root(), None, done)

    def download(self, m: MessageItem, att: AttachmentItem) -> None:
        widgets.run(self, self.core.files.download(self.chat, m, att), error=_("Download failed"))

    def react(self, m: MessageItem, emoji: str) -> None:
        widgets.run(self, self.core.messaging.react(self.chat, m, emoji), error=_("Could not react"))

    def toggle_task(self, m: MessageItem, task_index: int) -> None:
        if self.chat is None or m.retracted:
            return
        new_body = render.toggle_task_in_markdown(m.body, task_index)
        if not new_body or new_body == m.body:
            return
        if m.outgoing:
            widgets.run(self, self.core.messaging.correct(self.chat, m, new_body), error=_("Could not update task"))
        else:
            m.update(body=new_body)

            async def save_local():
                await self.core.db.run(lambda conn: conn.execute(
                    "UPDATE messages SET body = ? WHERE id = ?", (new_body, m.id)))

            widgets.run(self, save_local(), error=_("Could not save task"))

    def retry(self, m: MessageItem) -> None:
        widgets.run(self, self.core.messaging.retry(self.chat, m), error=_("Could not send"))

    def start_reply(self, m: MessageItem) -> None:
        self.composer.start_reply(m)

    def message_menu(self, row: Gtk.Widget, m: MessageItem | None, x, y, button: Gtk.Widget | None = None) -> None:
        if m is None or m.kind == "status" or self.chat is None:
            return
        self._menu_msg = m
        self._menu_selection = selected_text(row)
        menu = Gio.Menu()
        sec = Gio.Menu()
        if not m.retracted:
            sec.append(_("Reply"), "msg.reply")
            if m.body:
                if self._menu_selection:
                    sec.append(_("Copy selection"), "msg.copy")
                    sec.append(_("Copy message"), "msg.copy-message")
                else:
                    sec.append(_("Copy text"), "msg.copy")
                sec.append(_("Quote"), "msg.quote")
            sec.append(_("Forward…"), "msg.forward")
            if self.chat.type == "groupchat" and m.stanza_id:
                sec.append(_("Copy link"), "msg.copy-link")
        menu.append_section(None, sec)
        if m.attachments and not m.retracted:
            sec = Gio.Menu()
            for i, att in enumerate(m.attachments):
                name = att.name or _("file")
                many = len(m.attachments) > 1
                sec.append(_("Save “%s” as…") % name if many else _("Save as…"),
                           "msg.save-attachment(%d)" % i)
                sec.append(_("Open “%s”") % name if many else _("Open"), "msg.open-attachment(%d)" % i)
            menu.append_section(None, sec)
        sec = Gio.Menu()
        if m.outgoing and not m.retracted and m.kind in ("text", "me"):
            sec.append(_("Edit"), "msg.edit")
        sec.append(_("Delete for me"), "msg.delete-me")
        if m.outgoing and not m.retracted:
            sec.append(_("Delete for everyone"), "msg.delete-all")
        elif self.chat.type == "groupchat" and not m.retracted and self.core.muc.can_moderate(self.chat):
            sec.append(_("Remove as moderator…"), "msg.moderate")
        menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append(_("Message details"), "msg.details")
        menu.append_section(None, sec)
        pop = Gtk.PopoverMenu.new_from_model(menu)
        pop.set_has_arrow(button is not None)
        parent = button or row
        if button is None and x is not None and hasattr(self, "list_overlay"):
            ok, pt = row.compute_point(self.list_overlay, Graphene.Point().init(float(x), float(y)))
            if ok:
                parent = self.list_overlay
                x, y = pt.x, pt.y
        pop.set_parent(parent)
        if button is None and x is not None:
            rect = Gdk.Rectangle()
            rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
            pop.set_pointing_to(rect)
        pop.connect("closed", lambda p: GLib.idle_add(p.unparent))
        pop.popup()

    # ------------------------------------------------------------------ message actions
    def _delete_for_me(self, m: MessageItem) -> None:
        widgets.run(self, self.core.chats.delete_for_me(self.chat, m))

    def _delete_for_all(self, m: MessageItem) -> None:
        def go(resp):
            if resp == "delete":
                widgets.run(self, self.core.messaging.retract(self.chat, m), error=_("Could not delete"))
        if not self.settings["chats.confirm_delete"]:
            go("delete")
            return
        compat.alert(self, _("Delete for everyone?"),
                     _("The message is deleted on all devices. Apps that don't support deleting keep showing it."),
                     [("cancel", _("Cancel"), ""), ("delete", _("Delete"), "destructive")], go)

    def _moderate(self, m: MessageItem) -> None:
        entry = Gtk.Entry(placeholder_text=_("Reason (optional)"))

        def go(resp):
            if resp == "remove":
                widgets.run(self, self.core.muc.moderate(self.chat, m, entry.get_text()), error=_("Could not remove"))
        compat.alert(self, _("Remove this message?"), _("It is removed for everyone in the group."),
                     [("cancel", _("Cancel"), ""), ("remove", _("Remove"), "destructive")], go, extra=entry)

    async def _forward_message(self, src_chat: ChatItem | None, m: MessageItem, dest_chat: ChatItem) -> None:
        if m.attachments:
            urls = {a.url for a in m.attachments if a.url}
            caption = "" if (m.body or "").strip() in urls else m.body
            sent_any = False
            for i, att in enumerate(m.attachments):
                path = att.local_path if att.local_path and os.path.exists(att.local_path) else None
                if path is None and src_chat is not None and att.url:
                    path = await self.core.files.download(src_chat, m, att)
                if path:
                    await self.core.files.send_file(dest_chat, path, caption=caption if i == 0 else "")
                    sent_any = True
            if sent_any:
                return
        text = m.body or "\n".join(a.url for a in m.attachments if a.url)
        if text:
            await self.core.messaging.send_text(dest_chat, text)

    def _forward(self, m: MessageItem) -> None:
        from .dialogs import ChatPicker

        src_chat = self.chat

        def picked(chat):
            widgets.run(self, self._forward_message(src_chat, m, chat), error=_("Could not forward"))
            compat.toast(self, _("Forwarded to %s") % (chat.name or chat.jid))
        ChatPicker(self.window, _("Forward to…"), picked).present(self)

    def _details(self, m: MessageItem) -> None:
        from .dialogs import MessageDetails

        MessageDetails(self, m).present(self)

    def _select(self, m: MessageItem) -> None:
        m.selected = not m.selected

    def _copy_link(self, m: MessageItem) -> None:
        widgets.copy_text(self, "xmpp:%s?join;id=%s" % (self.chat.jid, m.stanza_id))

    # ------------------------------------------------------------------ chat actions
    def show_details(self) -> None:
        if self.chat is None:
            return
        from .details import DetailsDialog

        DetailsDialog(self.window, self.chat).present(self)

    def show_devices(self) -> None:
        if self.chat is None:
            return
        from .details import DetailsDialog

        DetailsDialog(self.window, self.chat, page="devices").present(self)

    def _toggle_flag(self, flag: str) -> None:
        chat = self.chat
        widgets.run(self, self.core.chats.set_flags(chat, **{flag: not getattr(chat, flag)}))

    def _mute(self, seconds: int) -> None:
        chat = self.chat
        until = -1 if seconds < 0 else (GLib.get_real_time() // 1000 + seconds * 1000 if seconds else 0)
        changed = chat.muted_until != until
        widgets.run(self, self.core.chats.set_flags(chat, muted_until=until))
        if not changed:
            self._update_menu()

    def _clear_history(self) -> None:
        chat = self.chat
        check = Gtk.CheckButton(label=_("Also forget this contact's encryption keys"))
        check.set_visible(chat.type == "chat")
        box = Gtk.ListBox(css_classes=["boxed-list"])
        box.append(check)

        async def go():
            await self.core.chats.clear_history(chat)
            if check.get_active() and chat.type == "chat":
                session = self.core.sessions.get(chat.account_id)
                if session is not None and session.online and self.core.omemo is not None:
                    await self.core.omemo.forget_contact(session, chat.jid)
                pq = getattr(self.core, "pq", None)
                if session is not None and pq is not None:
                    await pq.forget_contact(session, chat.jid)
                if self.core.pgp is not None:
                    await self.core.pgp.forget_contact(chat.account_id, chat.jid)
        compat.alert(self, _("Clear history?"), _("Messages are deleted from this computer only."),
                     [("cancel", _("Cancel"), ""), ("clear", _("Clear"), "destructive")],
                     lambda r: r == "clear" and widgets.run(self, go()), extra=box)

    def _close_chat(self) -> None:
        chat = self.chat
        widgets.run(self, self.core.chats.close(chat))
        self.window.show_chat(None)

    def _leave(self) -> None:
        chat = self.chat

        def go(resp):
            if resp == "leave":
                widgets.run(self, self.core.muc.leave(chat), error=_("Could not leave"))
                self.window.show_chat(None)
        compat.alert(self, _("Leave %s?") % (chat.name or chat.jid),
                     _("You stop getting its messages. You can join again later if the group allows it."),
                     [("cancel", _("Cancel"), ""), ("leave", _("Leave"), "destructive")], go)

    def _invite(self) -> None:
        from .dialogs import InviteDialog

        InviteDialog(self.window, self.chat).present(self)

    def _rejoin(self) -> None:
        chat = self.chat
        acc = self.core.accounts.get(chat.account_id)
        if acc is not None:
            widgets.run(self, self.core.muc.join(acc, chat.jid), error=_("Could not join"))

    def _accept_request(self) -> None:
        chat = self.chat
        acc = self.core.accounts.get(chat.account_id)
        widgets.run(self, self.core.accept_request(acc, chat.jid))

    def _block_request(self) -> None:
        chat = self.chat
        acc = self.core.accounts.get(chat.account_id)
        check = Gtk.CheckButton(label=_("Report as spam"))

        def go(resp):
            if resp == "block":
                widgets.run(self, self.core.decline_request(acc, chat.jid, block=True, spam=check.get_active()))
                self.window.show_chat(None)
        compat.alert(self, _("Block %s?") % chat.jid, _("You won't get messages or requests from them."),
                     [("cancel", _("Cancel"), ""), ("block", _("Block"), "destructive")], go, extra=check)

    # ------------------------------------------------------------------ members and search
    def _on_members_toggled(self, btn) -> None:
        active = btn.get_active()
        if self.split.get_show_sidebar() != active:
            self.split.set_show_sidebar(active)
        if not self._resizing and not self.window.narrow and self.chat is not None and \
                self.chat.type == "groupchat":
            self.settings["ui.members_panel"] = active

    def set_narrow(self, narrow: bool) -> None:
        group = self.chat is not None and self.chat.type == "groupchat"
        # Adw.OverlaySplitView shows its sidebar whenever it stops being collapsed: widening the window opened an
        # empty members panel beside one-to-one chats.  Put back what this chat shows, and do not take the change
        # for the user's choice.
        self._resizing = True
        try:
            self.split.set_collapsed(narrow)
            self.split.set_show_sidebar(not narrow and group and bool(self.settings["ui.members_panel"]))
        finally:
            self._resizing = False
        self.search_button.set_visible(not narrow)      # still in the chat menu and on Ctrl+F
        self.invite_button.set_visible(group and not narrow)    # likewise

    def _cancel_search(self) -> None:
        self._search_seq += 1
        if self._search_timer:
            GLib.source_remove(self._search_timer)
            self._search_timer = 0
        if self._search_fill_idle:
            GLib.source_remove(self._search_fill_idle)
            self._search_fill_idle = 0

    def _on_search_mode(self, *_a) -> None:
        if not self.search_bar.get_search_mode():
            self._cancel_search()
            if self.search_entry.get_text():
                self.search_entry.set_text("")
            widgets.clear(self.results)
            self._last_search_key = None
            self._last_result_keys = None
            self.stack.set_visible_child_name("messages")
            self._update_empty()

    def _on_search(self, entry) -> None:
        text = entry.get_text().strip()
        if self._search_timer:
            GLib.source_remove(self._search_timer)
            self._search_timer = 0
        if not text or self.chat is None:
            self._cancel_search()
            self._last_search_key = None
            self._last_result_keys = None
            self.stack.set_visible_child_name("messages")
            self._update_empty()
            return
        self._search_timer = GLib.timeout_add(120, self._run_search_debounced)

    def _on_search_activate(self, _entry) -> None:
        if self._search_timer:
            GLib.source_remove(self._search_timer)
            self._search_timer = 0
        self._run_search_debounced()

    def _run_search_debounced(self) -> bool:
        self._search_timer = 0
        if not hasattr(self, "search_entry") or self.chat is None:
            return False
        text = self.search_entry.get_text().strip()
        if not text:
            return False
        chat = self.chat
        key = (chat.id, text)
        if key == self._last_search_key and self.stack.get_visible_child_name() == "results":
            return False
        if self._search_fill_idle:
            GLib.source_remove(self._search_fill_idle)
            self._search_fill_idle = 0
        self._search_seq += 1
        seq = self._search_seq

        async def go():
            rows = await search_mod.search(self.core.db, text, chat.id)
            if not hasattr(self, "results") or chat is not self.chat or seq != self._search_seq:
                return
            if not self.search_bar.get_search_mode() or self.search_entry.get_text().strip() != text:
                return
            self._last_search_key = key
            self._apply_search_results(rows, seq)
        widgets.run(self, go())
        return False

    def _apply_search_results(self, rows: list[dict], seq: int) -> None:
        if not rows:
            self._last_result_keys = []
            row0 = self.results.get_row_at_index(0)
            if isinstance(row0, Adw.ActionRow):
                row0.set_title(_("Nothing found"))
                row0.set_subtitle("")
                row0.set_activatable(False)
                row0.set_sensitive(False)
                row0.msg_id = 0
            else:
                if row0 is not None:
                    self.results.remove(row0)
                empty_row = Adw.ActionRow(title=_("Nothing found"), sensitive=False)
                empty_row.set_title_lines(3)
                empty_row.msg_id = 0
                self.results.append(empty_row)
            while (extra := self.results.get_row_at_index(1)) is not None:
                self.results.remove(extra)
            self.stack.set_visible_child_name("results")
            return

        result_keys = [(r["id"], r["snippet"] or "") for r in rows]
        if result_keys == self._last_result_keys:
            self.stack.set_visible_child_name("results")
            return
        self._last_result_keys = result_keys

        def format_row(r: dict) -> tuple[str, str, int]:
            snippet = (r["snippet"] or "").replace("\x02", "\x00").replace("\x03", "\x01")
            snippet = widgets.escape(snippet).replace("\x00", "<b>").replace("\x01", "</b>")
            who = _("You") if r["direction"] == 1 else r["sender"]
            sub = "%s · %s %s" % (widgets.escape(who), widgets.day_label(r["timestamp"]),
                                  widgets.clock(r["timestamp"], self.settings))
            return snippet, sub, r["id"]

        batch = 25
        first_n = min(len(rows), batch)
        for i in range(first_n):
            title, sub, mid = format_row(rows[i])
            existing = self.results.get_row_at_index(i)
            if isinstance(existing, Adw.ActionRow):
                existing.set_title_lines(3)
                existing.set_title(title)
                existing.set_subtitle(sub)
                existing.set_activatable(True)
                existing.set_sensitive(True)
                existing.msg_id = mid
            else:
                if existing is not None:
                    self.results.remove(existing)
                row = Adw.ActionRow(title=title, activatable=True, subtitle=sub)
                row.set_title_lines(3)
                row.msg_id = mid
                self.results.append(row)
        while (extra := self.results.get_row_at_index(first_n)) is not None:
            self.results.remove(extra)
        self.stack.set_visible_child_name("results")

        if len(rows) > batch:
            idx = [batch]

            def fill_chunk() -> bool:
                if not hasattr(self, "results") or seq != self._search_seq:
                    if hasattr(self, "_search_fill_idle"):
                        self._search_fill_idle = 0
                    return False
                end = min(len(rows), idx[0] + batch)
                for i in range(idx[0], end):
                    title, sub, mid = format_row(rows[i])
                    row = Adw.ActionRow(title=title, activatable=True, subtitle=sub)
                    row.set_title_lines(3)
                    row.msg_id = mid
                    self.results.append(row)
                idx[0] = end
                if end >= len(rows):
                    self._search_fill_idle = 0
                    return False
                return True

            self._search_fill_idle = GLib.idle_add(fill_chunk)

    def _on_result(self, _lb, row) -> None:
        mid = getattr(row, "msg_id", 0)
        if not mid:
            return
        self.stack.set_visible_child_name("messages")
        self.jump_to(mid)

    # ------------------------------------------------------------------ misc
    def _on_drop(self, _target, value, _x, _y) -> bool:
        files = value.get_files() if hasattr(value, "get_files") else []
        paths = [f.get_path() for f in files if f.get_path()]
        if paths and self.chat is not None:
            self.composer.send_files(paths)
            return True
        return False

    def _apply_layout(self) -> None:
        for c in ("bubbles", "cozy", "compact"):
            self.list.remove_css_class(c)
        self.list.add_css_class(self.settings["appearance.layout"])

    def _chat_animations_enabled(self) -> bool:
        if not bool(self.settings["appearance.chat_animations"]):
            return False
        gtk_settings = Gtk.Settings.get_default()
        return gtk_settings is None or bool(gtk_settings.get_property("gtk-enable-animations"))

    def _prepare_animate_in(self) -> None:
        """Prepare the revealer state synchronously on chat switch without starting the fade yet."""
        if not self._chat_animations_enabled():
            self.reveal.set_transition_type(Gtk.RevealerTransitionType.NONE)
            self.reveal.set_reveal_child(True)
            return
        self.reveal.set_transition_type(Gtk.RevealerTransitionType.NONE)
        self.reveal.set_reveal_child(False)
        self.reveal.set_transition_type(Gtk.RevealerTransitionType.CROSSFADE)

    def _animate_in(self, seq: int | None = None) -> None:
        """Fade the chat into the message area, unless the user turned animations off (here or in GTK)."""
        if self._reveal_idle:
            GLib.source_remove(self._reveal_idle)
            self._reveal_idle = 0
        if not self._chat_animations_enabled():
            self.reveal.set_transition_type(Gtk.RevealerTransitionType.NONE)
            self.reveal.set_reveal_child(True)
            return
        if self.reveal.get_reveal_child() or self.reveal.get_transition_type() != Gtk.RevealerTransitionType.CROSSFADE:
            self.reveal.set_transition_type(Gtk.RevealerTransitionType.NONE)
            self.reveal.set_reveal_child(False)
            self.reveal.set_transition_type(Gtk.RevealerTransitionType.CROSSFADE)
        target_seq = self._open_seq if seq is None else seq
        self._reveal_idle = GLib.idle_add(self._reveal_chat, target_seq)

    def _reveal_chat(self, seq: int | None = None) -> bool:
        self._reveal_idle = 0
        if not hasattr(self, "reveal"):
            return False
        if seq is not None and seq != self._open_seq:
            return False
        self.reveal.set_reveal_child(True)
        return False

    def _on_chat_revealed(self, *_a) -> None:
        if hasattr(self, "reveal") and self.reveal.get_child_revealed() and getattr(self, "_stick", False) and \
                not self._at_bottom():
            self._settle_bottom()

    def _on_setting(self, _s, key: str) -> None:
        if key == "appearance.layout":
            self._apply_layout()
        if key in ("appearance.chat_animations", "appearance.message_animations"):
            return
        if key.startswith("appearance.") or key in ("chats.collapse_after", "chats.markdown_others",
                                                    "chats.quick_reactions"):
            for row in list(self.rows.values()):
                row._changed()

    def reply_last(self) -> None:
        """Ctrl+R: reply to the newest message from someone else."""
        if self.ml is None:
            return
        store = self.ml.store
        for i in range(store.get_n_items() - 1, -1, -1):
            m = store.get_item(i)
            if not m.outgoing and not m.retracted and m.kind in ("text", "me", "file"):
                self.start_reply(m)
                return

    def focus_composer(self) -> None:
        self.composer.grab_focus_text()
