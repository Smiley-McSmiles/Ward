"""Preferences, generated from the settings schema: one row per option, grouped and searchable, with "Advanced"
expanders.  Accounts get a sub-page each (connection, security, OpenPGP key, privacy, history, files)."""

from __future__ import annotations

import logging
import os
import weakref
from collections import OrderedDict

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk

from .. import deps, paths, schema, util
from ..core.models import AccountItem
from ..i18n import _
from . import compat, lifetime, widgets

log = logging.getLogger("ward.gui")

RECONNECT_KEYS = {"host", "port", "tls", "resource", "priority", "proxy", "proxy_host", "proxy_port", "proxy_user",
                  "allow_plain", "client_cert"}


# ================================================================================================ rows
def spec_row(spec: schema.Spec, value, on_change) -> Gtk.Widget | None:
    """One preference row of any type; on_change(new_value) is called with a coerced value."""
    title = _(spec.title) if spec.title else ""
    subtitle = _(spec.subtitle) if spec.subtitle else ""
    if spec.type == "bool":
        row = Adw.SwitchRow(title=title, subtitle=subtitle, active=bool(value))
        row.connect("notify::active", lambda r, _p: on_change(r.get_active()))
        return row
    if spec.type == "choice":
        row = Adw.ComboRow(title=title, subtitle=subtitle)
        row.set_model(Gtk.StringList.new([_(label) for _c, label in spec.choices]))
        values = [c for c, _l in spec.choices]
        if value in values:
            row.set_selected(values.index(value))
        row.connect("notify::selected", lambda r, _p: on_change(values[r.get_selected()]))
        return row
    if spec.type == "int":
        row = Adw.SpinRow.new_with_range(spec.min if spec.min is not None else 0,
                                         spec.max if spec.max is not None else 100000, spec.step or 1)
        row.set_title(title)
        unit = _(spec.unit) if spec.unit else ""
        row.set_subtitle(" · ".join(x for x in (subtitle, unit) if x))
        row.set_value(int(value or 0))
        row.connect("notify::value", lambda r, _p: on_change(int(r.get_value())))
        return row
    if spec.type == "font":
        row = Adw.ActionRow(title=title, subtitle=subtitle or _("Default"))
        btn = Gtk.FontDialogButton(valign=Gtk.Align.CENTER, level=Gtk.FontLevel.FAMILY)
        btn.set_dialog(Gtk.FontDialog())
        if value:
            from gi.repository import Pango

            btn.set_font_desc(Pango.FontDescription.from_string(value))
        reset = Gtk.Button(icon_name="edit-clear-symbolic", valign=Gtk.Align.CENTER, css_classes=["flat"],
                           tooltip_text=_("Default"))

        def font_set(b, _p):
            desc = b.get_font_desc()
            fam = desc.get_family() if desc is not None else ""
            row.set_subtitle(fam or _("Default"))
            on_change(fam or "")
        btn.connect("notify::font-desc", font_set)
        reset.connect("clicked", lambda *_: (btn.set_font_desc(None), row.set_subtitle(_("Default")), on_change("")))
        row.add_suffix(btn)
        row.add_suffix(reset)
        if value:
            row.set_subtitle(value)
        return row
    if spec.type == "color":
        cur = str(value or spec.default)
        row = Adw.ActionRow(title=title, subtitle=cur)
        btn = Gtk.ColorDialogButton(valign=Gtk.Align.CENTER)
        btn.set_dialog(Gtk.ColorDialog(with_alpha=False))
        rgba = Gdk.RGBA()
        if rgba.parse(cur):
            btn.set_rgba(rgba)
        reset = Gtk.Button(icon_name="edit-undo-symbolic", valign=Gtk.Align.CENTER, css_classes=["flat"],
                           tooltip_text=_("Default"))

        def color_set(b, _p):
            c = b.get_rgba()
            hx = "#%02x%02x%02x" % (round(c.red * 255), round(c.green * 255), round(c.blue * 255))
            row.set_subtitle(hx)
            on_change(hx)

        def color_reset(*_a):
            r = Gdk.RGBA()
            if r.parse(spec.default):
                btn.set_rgba(r)
            row.set_subtitle(spec.default)
            on_change(spec.default)

        btn.connect("notify::rgba", color_set)
        reset.connect("clicked", color_reset)
        row.add_suffix(btn)
        row.add_suffix(reset)
        return row
    if spec.type == "sound":
        return _sound_row(spec, title, value, on_change)
    if spec.type == "device":
        return _device_row(spec, title, subtitle, value, on_change)
    if spec.type in ("str", "list", "time_range"):
        text = ", ".join(value) if isinstance(value, list) else str(value or "")
        if spec.type == "list" and value and all(len(v) <= 4 for v in value):
            text = " ".join(value)     # emoji lists read better with spaces
        row = Adw.EntryRow(title=title, text=text, show_apply_button=True)
        if subtitle:
            row.set_tooltip_text(subtitle)

        def apply(r):
            t = r.get_text().strip()
            if spec.type == "list":
                parts = [p.strip() for p in (t.split(",") if "," in t else t.split())]
                v = [p for p in parts if p]
            else:
                v = t
            try:
                v = schema.coerce(spec, v)
            except ValueError as e:
                r.add_css_class("error")
                compat.toast(r, str(e))
                return
            r.remove_css_class("error")
            on_change(v)
        row.connect("apply", apply)
        return row
    return None


def _sound_row(spec: schema.Spec, title: str, value, on_change) -> Gtk.Widget:
    """A notification sound: the system's default, or an audio file chosen with a file chooser."""
    row = Adw.ActionRow(title=title)
    current = [str(value or spec.default)]

    def describe() -> None:
        v = current[0]
        row.set_subtitle(_("Default") if v == spec.default else os.path.basename(v) if os.path.isabs(v) else v)
        row.set_tooltip_text(v if os.path.isabs(v) else None)
        reset.set_visible(v != spec.default)

    def set_value(v: str) -> None:
        current[0] = v
        describe()
        on_change(v)

    def play(*_a) -> None:
        app = Gio.Application.get_default()
        if app is not None and hasattr(app, "play_sound"):
            app.play_sound(current[0])

    def choose(*_a) -> None:
        dialog = Gtk.FileDialog(title=_("Choose a sound"))
        audio = Gtk.FileFilter(name=_("Sounds"))
        for mime in ("audio/ogg", "audio/x-vorbis+ogg", "audio/x-wav", "audio/wav", "audio/x-flac", "audio/flac",
                     "audio/mpeg", "audio/opus"):
            audio.add_mime_type(mime)
        for pattern in ("*.oga", "*.ogg", "*.opus", "*.wav", "*.flac", "*.mp3"):
            audio.add_pattern(pattern)
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(audio)
        dialog.set_filters(filters)
        dialog.set_default_filter(audio)
        if os.path.isabs(current[0]) and os.path.exists(current[0]):
            dialog.set_initial_file(Gio.File.new_for_path(current[0]))

        def done(d, res):
            try:
                f = d.open_finish(res)
            except GLib.Error:
                return      # cancelled
            if f is not None and f.get_path():
                set_value(f.get_path())
                play()
        root = row.get_root()
        dialog.open(root if isinstance(root, Gtk.Window) else None, None, done)

    preview = Gtk.Button(icon_name="media-playback-start-symbolic", valign=Gtk.Align.CENTER, css_classes=["flat"],
                         tooltip_text=_("Play"))
    preview.connect("clicked", play)
    pick = Gtk.Button(icon_name="document-open-symbolic", valign=Gtk.Align.CENTER, css_classes=["flat"],
                      tooltip_text=_("Choose a sound file…"))
    pick.connect("clicked", choose)
    reset = Gtk.Button(icon_name="edit-undo-symbolic", valign=Gtk.Align.CENTER, css_classes=["flat"],
                       tooltip_text=_("Use the default sound"))
    reset.connect("clicked", lambda *_: set_value(spec.default))
    for b in (preview, pick, reset):
        row.add_suffix(b)
    row.set_activatable_widget(pick)
    describe()
    return row


def _device_row(spec: schema.Spec, title: str, subtitle: str, value, on_change) -> Gtk.Widget:
    """A microphone or speaker list from GStreamer's device monitor; empty means the system default."""
    from ..core.calls import media

    devices = media.audio_devices(spec.device)
    choices: list[tuple[str, str]] = [("", _("System default"))]
    choices += [(d.key, d.label) for d in devices]
    if value and value not in {key for key, _label in choices}:
        choices.append((value, _("%s (not connected)") % value))
    row = Adw.ComboRow(title=title, subtitle=subtitle)
    row.set_model(Gtk.StringList.new([label for _key, label in choices]))
    keys = [key for key, _label in choices]
    if value in keys:
        row.set_selected(keys.index(value))
    row.connect("notify::selected", lambda r, _p: on_change(keys[r.get_selected()]))
    return row


def build_groups(page: Adw.PreferencesPage, specs: list[tuple[str, schema.Spec]], get, set_,
                 rows: dict | None = None) -> dict:
    """Groups in schema order, advanced options in an expander at the end of their group."""
    groups: OrderedDict[str, list] = OrderedDict()
    for key, spec in specs:
        groups.setdefault(spec.group, []).append((key, spec))
    out = {}
    for gname, items in groups.items():
        g = Adw.PreferencesGroup(title=_(gname) if gname else "")
        page.add(g)
        out[gname] = g
        advanced = None
        for key, spec in items:
            row = spec_row(spec, get(key), lambda v, k=key: set_(k, v))
            if row is None:
                continue
            if rows is not None:
                rows[key] = row
            if spec.advanced:
                if advanced is None:
                    advanced = Adw.ExpanderRow(title=_("Advanced"))
                advanced.add_row(row)
            else:
                g.add(row)
        if advanced is not None:
            g.add(advanced)
    return out


# ================================================================================================ dialog
class Preferences:
    def __init__(self, window, page: str = ""):
        self.window = window
        self.core = window.core
        self.settings = self.core.settings
        self.d = compat.preferences_dialog()
        lifetime.forget_when_closed(self, self.d)
        self.pages: dict[str, Adw.PreferencesPage] = {}
        for key, title, icon in schema.PAGES:
            p = Adw.PreferencesPage(title=_(title), icon_name=icon, name=key)
            self.pages[key] = p
            specs = [(k, s) for k, s in schema.SPECS.items() if s.page == key]
            groups = build_groups(p, specs, lambda k: self.settings[k], self._set)
            extra = getattr(self, "_page_" + key, None)
            if extra is not None:
                extra(p, groups)
            self.d.add(p)
        if page in self.pages:
            self.d.set_visible_page_name(page)

    def present(self, parent: Gtk.Widget) -> None:
        compat.present_preferences(self.d, parent)

    def _set(self, key: str, value) -> None:
        try:
            self.settings[key] = value
        except ValueError as e:
            compat.toast(self.d, str(e))

    # ------------------------------------------------------------------ extra rows per page
    def _page_calls(self, page, groups) -> None:
        g = groups.get("Network")
        if g is None:
            return
        row = Adw.ActionRow(title=_("Test TURN relay"),
                            subtitle=_("Ask the TURN server for an allocation and check the credentials"))
        button = Gtk.Button(label=_("Test"), valign=Gtk.Align.CENTER)
        button.connect("clicked", lambda *_: self._test_turn(button))
        row.add_suffix(button)
        g.add(row)

    def _test_turn(self, widget: Gtk.Widget) -> None:
        async def go():
            from ..core import stun, turn

            session = next((s for s in self.core.sessions.values() if s.online), None)
            services = await self.core.turn.for_session(session) if session is not None \
                else self.core.turn.manual()
            candidates = [s for s in services if s.type == "turn"] or \
                [s for s in services if s.type == "stun"]
            if not candidates:
                compat.toast(widget, _("Configure a TURN or STUN server first"))
                return
            chosen = candidates[0]
            result = await turn.test_service(chosen, self.settings)
            if isinstance(result, stun.Binding):
                body = result.message
                if result.address:
                    body = _("STUN works; the server sees you at %s") % result.address
            elif result.ok:
                body = _("TURN allocation succeeded through %(server)s.\nRealm: %(realm)s\nRelay: %(relay)s") % {
                    "server": turn.describe(chosen), "realm": result.realm or _("none"),
                    "relay": result.relay or _("none")}
                if not result.auth:
                    body += "\n\n" + _("The server answered without authentication: no realm or nonce. "
                                          "Enable lt-cred-mech and a realm in coturn, or enable_turn and a "
                                          "secret in eturnal.")
            else:
                body = result.message
                if result.realm:
                    body += "\n\n" + _("Realm: %s") % result.realm
            compat.alert(self.d, _("TURN test"), body, [("close", _("Close"), "")], default="close")

        widgets.run(widget, go(), error=_("TURN test failed"))

    def _page_general(self, page, groups) -> None:
        if paths.in_flatpak():
            return
        g = groups.get("Running")
        if g is not None and not self.window.app.background_supported():
            g.set_description(_("Your desktop may stop apps running in the background"))

    def _page_accounts(self, page, groups) -> None:
        self.accounts_group = Adw.PreferencesGroup(title=_("Accounts"))
        page.add(self.accounts_group)
        add = Gtk.Button(icon_name="list-add-symbolic", css_classes=["flat"], tooltip_text=_("Add account"))
        add.connect("clicked", lambda *_: self.window.show_welcome(True))
        self.accounts_group.set_header_suffix(add)
        self._account_rows: list[Gtk.Widget] = []
        self._fill_accounts()
        h = self.core.accounts.store.connect("items-changed", lambda *_: self._fill_accounts())

        def disconnect_accounts() -> None:
            if GObject.signal_handler_is_connected(self.core.accounts.store, h):
                self.core.accounts.store.disconnect(h)

        lifetime.on_closed(self.d, disconnect_accounts)

    def _fill_accounts(self) -> None:
        for r in self._account_rows:
            lifetime.release(r)
            self.accounts_group.remove(r)
        self._account_rows = []
        for acc in self.core.accounts.list():
            row = Adw.ActionRow(title=widgets.escape(acc.display_name), subtitle=acc.jid, activatable=True)
            row.add_prefix(widgets.RowAvatar(36, acc.display_name, acc.avatar,
                                             acc.show if acc.state == "online" else "offline"))
            row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
            row.connect("activated", lambda _r, a=acc: compat.prefs_push(self.d, AccountPage(self, a).page))
            self.accounts_group.add(row)
            self._account_rows.append(row)
        if not self._account_rows:
            row = Adw.ActionRow(title=_("No accounts"))
            self.accounts_group.add(row)
            self._account_rows.append(row)

    def _page_encryption(self, page, groups) -> None:
        enc = groups.get("Encryption")
        pq = getattr(self.core, "pq", None)
        if enc is not None and pq is not None:
            pq_row = Adw.ActionRow(
                title=_("Ward PQ (PQXDH + SPQR)"),
                subtitle=_("Post-quantum backend active") if pq.available else _("Rust PQ library not built"),
            )
            pq_row.add_suffix(Gtk.Image.new_from_icon_name(
                "emblem-ok-symbolic" if pq.available else "dialog-information-symbolic"
            ))
            enc.add(pq_row)
            if pq.available:
                repair_row = Adw.ActionRow(
                    title=_("Repair Ward PQ"),
                    subtitle=_("Rotate prekeys, clear broken sessions, and republish bundle (keeps your identity)"),
                    activatable=True,
                )
                repair_row.add_suffix(Gtk.Image.new_from_icon_name("view-refresh-symbolic"))
                repair_row.connect("activated", lambda *_: self._pick_account_then(self._repair_pq))
                enc.add(repair_row)
        if enc is not None:
            diag_row = Adw.ActionRow(
                title=_("Encryption Diagnostics"),
                subtitle=_("Check live PEP device lists, prekey health, and recent encryption errors"),
                activatable=True,
            )
            diag_row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
            diag_row.connect("activated", lambda *_: self._pick_account_then(self._show_diagnostics))
            enc.add(diag_row)
        if self.core.omemo is None or not deps.legacy_omemo_available():
            if enc is not None:
                row = Adw.ActionRow(title=_("Install encryption support…") if self.core.omemo is None
                                    else _("Add legacy OMEMO for older apps…"), activatable=True,
                                    subtitle=_("Downloads the OMEMO libraries into Ward's own folder"))
                row.add_suffix(Gtk.Image.new_from_icon_name("folder-download-symbolic"))
                row.connect("activated", lambda *_: self.window.app.install_encryption(self.d))
                enc.add(row)
        g = Adw.PreferencesGroup(title=_("Your devices"))
        page.add(g)
        for acc in self.core.accounts.list():
            row = Adw.ActionRow(title=widgets.escape(acc.display_name), subtitle=_("Fingerprints, QR code, trust "
                                                                                    "export"), activatable=True)
            row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
            row.connect("activated", lambda _r, a=acc: self._own_devices(a))
            g.add(row)
        pgp = groups.get("OpenPGP")
        if pgp is not None:
            from ..core.pgp import gnupg

            binary = gnupg.find_gpg(self.settings["pgp.gpg_binary"], self.settings["pgp.use_gpgman"])
            _gm_bin, gm_home = gnupg.gpgman_settings()
            lines = [_("gpg: %s") % (binary or _("not found"))]
            if os.path.isfile(gnupg.gpgman_settings_file()):
                lines.append(_("GPGMan settings found: keyring %s") % (gm_home or "~/.gnupg"))
            elif gnupg.gpgman_installed():
                lines.append(_("GPGMan is installed"))
            else:
                lines.append(_("GPGMan (github.com/Smiley-McSmiles/GPGMan) manages GnuPG keys and shares them with "
                               "Ward"))
            pgp.set_description("\n".join(widgets.escape(x) for x in lines))
            if gnupg.gpgman_installed() and not paths.in_flatpak():
                btn = Gtk.Button(label=_("Open GPGMan"), css_classes=["flat"], valign=Gtk.Align.CENTER)
                btn.connect("clicked", lambda *_: _spawn([gnupg.gpgman_installed()]))
                pgp.set_header_suffix(btn)

    def _own_devices(self, acc: AccountItem) -> None:
        from .trust import DevicesDialog

        DevicesDialog(self.window, acc, acc.jid).present(self.d)

    def _pick_account_then(self, callback) -> None:
        accounts = self.core.accounts.list()
        if not accounts:
            compat.toast(self.d, _("Add an account first"))
            return
        if len(accounts) == 1:
            callback(accounts[0])
            return
        from .dialogs import AccountPicker

        AccountPicker(self.window, callback).present(self.d)

    def _repair_pq(self, acc: AccountItem) -> None:
        pq = getattr(self.core, "pq", None)
        if pq is None or not pq.available:
            compat.toast(self.d, _("Ward PQ is not available"))
            return

        def go(resp: str) -> None:
            if resp != "repair":
                return

            async def run_repair() -> str:
                from types import SimpleNamespace

                session = self.core.sessions.get(acc.id) or SimpleNamespace(account=acc, jid=acc.jid, online=False)
                return await pq.repair(session)

            widgets.run(
                self.d,
                run_repair(),
                done=lambda msg: compat.toast(self.d, msg),
                error=_("Repair Ward PQ failed"),
            )

        compat.alert(
            self.d,
            _("Repair Ward PQ for %s?") % acc.jid,
            _("This keeps your device identity and verified fingerprints, rotates your signed prekeys and "
              "one-time prekeys, clears stored peer PQ sessions so contacts cleanly re-handshake, and "
              "republishes your bundle to the server."),
            [("cancel", _("Cancel"), ""), ("repair", _("Repair"), "suggested")],
            go,
            default="repair",
        )

    def _show_diagnostics(self, acc: AccountItem) -> None:
        EncryptionDiagnosticsDialog(self.window, acc).present(self.d)

    def _page_storage(self, page, groups) -> None:
        g = Adw.PreferencesGroup(title=_("Usage"))
        page.add(g)
        cache = Adw.ActionRow(title=_("Cache"), subtitle="…")
        clear = Gtk.Button(label=_("Clear"), valign=Gtk.Align.CENTER)
        cache.add_suffix(clear)
        g.add(cache)
        db = Adw.ActionRow(title=_("Message database"), subtitle="…")
        compact = Gtk.Button(label=_("Compact"), valign=Gtk.Align.CENTER)
        db.add_suffix(compact)
        g.add(db)
        folder = Adw.ActionRow(title=_("Data folder"), subtitle=paths.data_dir(), activatable=True)
        folder.add_suffix(Gtk.Image.new_from_icon_name("folder-open-symbolic"))
        folder.connect("activated", lambda *_: widgets.open_file(self.window, paths.data_dir()))
        g.add(folder)

        async def sizes():
            usage = await self.core.files.cache_usage()
            size = await self.core.db.size()
            if cache.get_root() is None:
                return
            cache.set_subtitle(util.human_size(usage))
            db.set_subtitle(util.human_size(size))

        widgets.run(cache, sizes(), loads=True)

        async def do_clear():
            await self.core.files.clear_cache()
            await sizes()

        async def do_compact():
            await self.core.db.compact()
            await sizes()
        clear.connect("clicked", lambda *_: widgets.run(self.d, do_clear()))
        compact.connect("clicked", lambda *_: widgets.run(self.d, do_compact()))

    def _page_advanced(self, page, groups) -> None:
        g = Adw.PreferencesGroup(title=_("About this installation"))
        page.add(g)
        cfg = Adw.ActionRow(title=_("Config folder"), subtitle=paths.config_dir(), activatable=True)
        cfg.add_suffix(Gtk.Image.new_from_icon_name("folder-open-symbolic"))
        cfg.connect("activated", lambda *_: widgets.open_file(self.window, paths.ensure(paths.config_dir())))
        g.add(cfg)
        rep = Adw.ActionRow(title=_("Libraries and optional features"), activatable=True,
                            subtitle=_("What is installed, and how to install what is missing"))
        rep.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        rep.connect("activated", lambda *_: _report_dialog(self.d))
        g.add(rep)
        log_row = Adw.ActionRow(title=_("Log file"), subtitle=paths.log_file())
        log_row.add_css_class("property")
        g.add(log_row)


def _report_dialog(parent) -> None:
    from .dialogs import text_view_dialog

    text_view_dialog(parent, _("Libraries"), deps.report())


class EncryptionDiagnosticsDialog:
    """Modal Adw.Dialog showing a live monospace encryption health report with Copy Report and Re-run."""

    def __init__(self, window, acc: AccountItem):
        self.window = window
        self.core = window.core
        self.acc = acc
        self.dialog = compat.Dialog(_("Encryption Diagnostics"), 580, 540)
        self.toasts = Adw.ToastOverlay()
        tv = Adw.ToolbarView()
        header = Adw.HeaderBar()
        self.rerun_btn = Gtk.Button(label=_("Re-run"))
        self.rerun_btn.connect("clicked", lambda *_: self._run())
        header.pack_start(self.rerun_btn)
        self.copy_btn = Gtk.Button(label=_("Copy Report"), css_classes=["suggested-action"])
        self.copy_btn.connect("clicked", lambda *_: self._copy())
        header.pack_end(self.copy_btn)
        tv.add_top_bar(header)

        self.view = Gtk.TextView(
            editable=False,
            monospace=True,
            wrap_mode=Gtk.WrapMode.WORD_CHAR,
            top_margin=12,
            bottom_margin=12,
            left_margin=12,
            right_margin=12,
        )
        sc = Gtk.ScrolledWindow(vexpand=True)
        sc.set_child(self.view)
        tv.set_content(sc)
        self.toasts.set_child(tv)
        self.dialog.set_child(self.toasts)
        self._closed = False
        self._report = ""
        self.dialog.on_closed(self._on_closed)
        lifetime.forget_when_closed(self, self.dialog.widget)
        self._run()

    def _on_closed(self) -> None:
        self._closed = True
        w = self.dialog.widget
        GLib.idle_add(lambda: lifetime.disconnect_all(w) and False)

    def present(self, parent: Gtk.Widget) -> None:
        self.dialog.present(parent)

    def _copy(self) -> None:
        if not self._report:
            return
        widgets.copy_text(self.copy_btn, self._report)
        self.toasts.add_toast(Adw.Toast(title=_("Diagnostics report copied"), timeout=3))

    def _run(self) -> None:
        self.rerun_btn.set_sensitive(False)
        self.copy_btn.set_sensitive(False)
        self.view.get_buffer().set_text(_("Running encryption diagnostics…"))
        ref = weakref.ref(self)

        async def go() -> str:
            from types import SimpleNamespace

            session = self.core.sessions.get(self.acc.id) or SimpleNamespace(
                account=self.acc, jid=self.acc.jid, online=False
            )
            return await self.core.e2e.diagnostics_report(session)

        def done(text: str) -> None:
            dlg = ref()
            if dlg is None or dlg._closed:
                return
            dlg._report = text
            dlg.view.get_buffer().set_text(text)
            dlg.rerun_btn.set_sensitive(True)
            dlg.copy_btn.set_sensitive(True)

        def err(exc: Exception) -> None:
            dlg = ref()
            if dlg is None or dlg._closed:
                return
            msg = _("Diagnostics failed: %s") % exc
            dlg._report = msg
            dlg.view.get_buffer().set_text(msg)
            dlg.rerun_btn.set_sensitive(True)
            dlg.copy_btn.set_sensitive(True)

        widgets.run(self.toasts, go(), done=done, on_error=err, loads=True)


def _spawn(argv: list[str]) -> None:
    try:
        GLib.spawn_async(argv, flags=GLib.SpawnFlags.SEARCH_PATH)
    except GLib.Error as e:
        log.info("could not start %s: %s", argv[0], e)


# ================================================================================================ accounts
class AccountPage:
    def __init__(self, prefs: Preferences, acc: AccountItem):
        self.prefs = prefs
        self.core = prefs.core
        self.acc = acc
        self.window = prefs.window
        page = Adw.PreferencesPage()
        self.content = page
        top = Adw.PreferencesGroup()
        page.add(top)
        state = Adw.ActionRow(title=widgets.escape(acc.display_name), subtitle=self._state_text())
        state.add_prefix(widgets.RowAvatar(48, acc.display_name, acc.avatar))
        self.state_row = state
        self.connect_button = Gtk.Button(valign=Gtk.Align.CENTER)
        self.connect_button.connect("clicked", lambda *_: self._toggle_connection())
        state.add_suffix(self.connect_button)
        top.add(state)
        self_ref = weakref.ref(self)
        h = acc.connect("notify::state", lambda *_: (ap := self_ref()) is not None and ap._update_state())
        self._update_state()

        specs = [(k, s) for k, s in schema.ACCOUNT_SPECS.items() if s.type != "json" and k not in ("pgp_key",)]
        self.rows: dict[str, Gtk.Widget] = {}
        groups = build_groups(page, specs, acc.option, self._set, self.rows)
        self._proxy_rows(acc.option("proxy"))
        conn = groups.get("Connection")
        if conn is not None:
            rc = compat.button_row(_("Reconnect now"), "view-refresh-symbolic")
            compat.row_activated(rc, lambda: widgets.run(self.window, self.core.reconnect(acc)))
            conn.add(rc)
        sec = groups.get("Security")
        if sec is not None:
            self._pins(sec)
        if self.core.pgp is not None and self.core.settings["pgp.enabled"]:
            self._pgp_group(page)
        actions = Adw.PreferencesGroup()
        page.add(actions)
        for title, cb, css in ((_("Profile…"), lambda: self.window.show_profile(acc), ""),
                               (_("Your devices and keys…"), lambda: prefs._own_devices(acc), ""),
                               (_("Server administration…"), self._admin, ""),
                               (_("Remove account from Ward…"), self._remove, "error")):
            r = Adw.ActionRow(title=title, activatable=True)
            if css:
                r.add_css_class(css)
            r.connect("activated", lambda *_a, cb=cb: cb())
            actions.add(r)
        self.page = compat.subpage(acc.jid, page)
        acc_ref = weakref.ref(acc)
        page_ref = weakref.ref(self.page)
        state_hid = [h]

        def cleanup_page() -> None:
            hid = state_hid[0]
            if not hid:
                return
            state_hid[0] = 0
            a = acc_ref()
            if a is not None and GObject.signal_handler_is_connected(a, hid):
                a.disconnect(hid)
            p = page_ref()
            if p is not None:
                lifetime.disconnect_all(p)
            ap = self_ref()
            if ap is not None:
                vars(ap).clear()

        lifetime.when_unrooted(self.page, cleanup_page)
        lifetime.on_closed(prefs.d, cleanup_page)

    def _state_text(self) -> str:
        from .sidebar import Sidebar

        return widgets.escape(Sidebar._account_state_text(self.acc))

    def _update_state(self) -> None:
        self.state_row.set_subtitle(self._state_text())
        online = self.acc.state in ("online", "connecting")
        self.connect_button.set_label(_("Disconnect") if online else _("Connect"))

    def _toggle_connection(self) -> None:
        if self.acc.state in ("online", "connecting"):
            widgets.run(self.window, self.core.set_presence(self.acc, "offline"))
        else:
            widgets.run(self.window, self.core.set_presence(self.acc, self.acc.show if self.acc.show != "offline"
                                                            else "available"))

    def _proxy_rows(self, proxy: str) -> None:
        for k in ("proxy_host", "proxy_port", "proxy_user"):
            if k in self.rows:
                self.rows[k].set_visible(proxy in ("socks5", "http"))

    def _set(self, key: str, value) -> None:
        acc = self.acc
        if key == "proxy":
            self._proxy_rows(value)

        async def go():
            if key == "enabled":
                await self.core.set_enabled(acc, bool(value))
                return
            await self.core.accounts.set_option(acc, key, value)
            if key == "store_password":
                from ..core import secrets

                s = self.core.sessions.get(acc.id)
                if value == "never":
                    await secrets.clear(acc.jid)
                elif s is not None and s.password:
                    await secrets.store(acc.jid, s.password, value)
        widgets.run(self.prefs.d, go())
        if key in RECONNECT_KEYS:
            compat.toast(self.prefs.d, _("Reconnect to use the new connection settings"))

    def _pins(self, group: Adw.PreferencesGroup) -> None:
        pins = [p for p in (self.acc.option("pinned_certs") or []) if isinstance(p, dict)]
        if not pins:
            return
        exp = Adw.ExpanderRow(title=_("Trusted certificates"), subtitle=_("Certificates you accepted manually"))
        for p in pins:
            fp = p.get("sha256", "")
            r = Adw.ActionRow(title=widgets.escape(p.get("subject") or p.get("domain") or "?"),
                              subtitle=":".join(fp[i:i + 2] for i in range(0, min(len(fp), 32), 2)) + "…")
            rm = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER, css_classes=["flat"],
                            tooltip_text=_("Stop trusting"))
            rm.connect("clicked", lambda *_a, fp=fp, r=r: self._unpin(fp, exp, r))
            r.add_suffix(rm)
            exp.add_row(r)
        group.add(exp)

    def _unpin(self, fp: str, exp, row) -> None:
        pins = [p for p in (self.acc.option("pinned_certs") or []) if isinstance(p, dict) and p.get("sha256") != fp]
        self.acc.options["pinned_certs"] = pins
        widgets.run(self.prefs.d, self.core.accounts.save_options(self.acc))
        exp.remove(row)

    # ------------------------------------------------------------------ OpenPGP
    def _pgp_group(self, page: Adw.PreferencesPage) -> None:
        g = Adw.PreferencesGroup(title=_("OpenPGP key"),
                                 description=_("The key others use to encrypt to you with OpenPGP. Keys come from "
                                               "the GnuPG keyring that GPGMan shares, or a file GPGMan exported."))
        page.add(g)
        self.pgp_g = g
        self.key_row = Adw.ComboRow(title=_("Key"))
        self.key_row.set_model(Gtk.StringList.new([_("Loading…")]))
        self.key_row.set_sensitive(False)
        g.add(self.key_row)
        self.keys: list = []
        gen = compat.button_row(_("Create a new key"), "list-add-symbolic")
        compat.row_activated(gen, self._generate)
        g.add(gen)
        imp = compat.button_row(_("Import a key file (.asc from GPGMan)…"), "document-open-symbolic")
        compat.row_activated(imp, self._import)
        g.add(imp)
        exp_pub = compat.button_row(_("Export public key…"), "document-save-symbolic")
        compat.row_activated(exp_pub, self._export_public)
        g.add(exp_pub)
        exp_sec = compat.button_row(_("Export secret key (backup)…"), "document-save-symbolic")
        compat.row_activated(exp_sec, self._export_secret)
        g.add(exp_sec)
        widgets.run(self.key_row, self._load_keys(),
                    on_error=lambda e: hasattr(self, "key_row") and self.key_row.set_subtitle(str(e)),
                    loads=True)

    async def _load_keys(self) -> None:
        pgp = self.core.pgp
        if not pgp.available:
            self.key_row.set_model(Gtk.StringList.new([_("gpg is not installed")]))
            return
        keys = await pgp.secret_keys()
        if not hasattr(self, "key_row"):
            return
        self.keys = keys
        current = pgp.own_key(self.acc.id)
        labels = [_("None")] + ["%s · %s" % (k.name, k.fingerprint[-16:]) for k in self.keys]
        self.key_row.set_model(Gtk.StringList.new(labels))
        sel = 0
        for i, k in enumerate(self.keys, start=1):
            if k.fingerprint.upper() == current:
                sel = i
        self.key_row.set_selected(sel)
        self.key_row.set_sensitive(True)
        if not getattr(self, "_key_handler", 0):
            self._key_handler = self.key_row.connect("notify::selected", lambda r, _p: self._choose(r.get_selected()))
        matching = [k for k in self.keys if self.acc.jid.lower() in k.xmpp_jids]
        self.key_row.set_subtitle(_("Keys with “xmpp:%s” in the user id work best with other apps") % self.acc.jid
                                  if self.keys and not matching else "")

    def _choose(self, index: int) -> None:
        fp = self.keys[index - 1].fingerprint if 0 < index <= len(self.keys) else ""
        widgets.run(self.prefs.d, self.core.pgp.choose_key(self.acc, fp),
                    done=lambda _r: compat.toast(self.prefs.d, _("Key published") if fp else _("No key")))

    def _generate(self) -> None:
        def go(resp):
            if resp != "create":
                return
            compat.toast(self.prefs.d, _("Creating a key; gpg may ask for a passphrase"))
            widgets.run(self.prefs.d, self.core.pgp.generate_key(self.acc), done=lambda _fp: widgets.run(
                self.prefs.d, self._load_keys()))
        compat.alert(self.prefs.d, _("Create an OpenPGP key?"),
                     _("A new key for xmpp:%s is created in the shared GnuPG keyring, so GPGMan shows it too.")
                     % self.acc.jid, [("cancel", _("Cancel"), ""), ("create", _("Create"), "suggested")], go)

    def _import(self) -> None:
        dialog = Gtk.FileDialog(title=_("Import an OpenPGP key"))
        f = Gtk.FileFilter()
        f.set_name(_("OpenPGP keys"))
        for pat in ("*.asc", "*.gpg", "*.pgp", "*.key"):
            f.add_pattern(pat)
        from gi.repository import Gio

        store = Gio.ListStore.new(Gtk.FileFilter)
        store.append(f)
        dialog.set_filters(store)
        exports = os.path.expanduser("~/GPGMan")
        if os.path.isdir(exports):
            dialog.set_initial_folder(Gio.File.new_for_path(exports))

        def imported(fps) -> None:
            compat.toast(self.prefs.d, _("Imported %d keys") % len(fps))
            if not fps or self.core.pgp.own_key(self.acc.id):
                widgets.run(self.prefs.d, self._load_keys())
                return

            async def choose_first():
                # A fresh install has no key chosen yet: use the secret key that was just restored.
                secret = {k.fingerprint for k in await self.core.pgp.secret_keys()}
                for fp in fps:
                    if fp in secret:
                        await self.core.pgp.choose_key(self.acc, fp)
                        return fp
                return ""

            widgets.run(self.prefs.d, choose_first(), done=lambda _fp: widgets.run(self.prefs.d, self._load_keys()))

        def done(d, res):
            try:
                file = d.open_finish(res)
            except GLib.Error:
                return
            if file is None or not file.get_path():
                return
            widgets.run(self.prefs.d, self.core.pgp.import_file(file.get_path()), done=imported)
        dialog.open(self.window, None, done)

    def _export_public(self) -> None:
        if not self.core.pgp.own_key(self.acc.id):
            compat.toast(self.prefs.d, _("Choose an OpenPGP key first"))
            return
        widgets.run(self.prefs.d, self.core.pgp.export_public_key(self.acc.id),
                    done=lambda blob: self._save_key(blob, "ward-openpgp-public.asc"))

    def _export_secret(self) -> None:
        if not self.core.pgp.own_key(self.acc.id):
            compat.toast(self.prefs.d, _("Choose an OpenPGP key first"))
            return
        pw = Adw.PasswordEntryRow(title=_("Passphrase"))
        box = Gtk.ListBox(css_classes=["boxed-list"])
        box.append(pw)

        def go(resp):
            if resp != "export":
                return
            widgets.run(self.prefs.d, self.core.pgp.export_secret_key(self.acc.id, pw.get_text() or None),
                        done=lambda blob: self._save_key(blob, "ward-openpgp-secret.asc", private=True))
        compat.alert(self.prefs.d, _("Export your secret key"),
                     _("The file contains your private key: anyone who has it and its passphrase can read and "
                       "sign messages as you. Keep it safe. Leave the passphrase empty if the key has none, or "
                       "to let gpg ask for it in its own window."),
                     [("cancel", _("Cancel"), ""), ("export", _("Export"), "suggested")], go, extra=box)

    def _save_key(self, blob: bytes, name: str, private: bool = False) -> None:
        dialog = Gtk.FileDialog(initial_name=name)

        def done(d, res):
            try:
                f = d.save_finish(res)
            except GLib.Error:
                return
            if f is None or not f.get_path():
                return
            try:
                if private:
                    widgets.write_private(f.get_path(), blob)
                else:
                    with open(f.get_path(), "wb") as fh:
                        fh.write(blob)
            except OSError as e:
                compat.toast(self.prefs.d, _("Could not save the file: %s") % e)
                return
            compat.toast(self.prefs.d, _("Exported to %s") % f.get_path())
        dialog.save(self.window, None, done)

    # ------------------------------------------------------------------ actions
    def _admin(self) -> None:
        from .admin import AdminDialog

        AdminDialog(self.window, self.acc).present(self.prefs.d)

    def _remove(self) -> None:
        acc = self.acc

        def go(resp):
            if resp == "remove":
                compat.prefs_pop(self.prefs.d)
                widgets.run(self.window, self.core.remove_account(acc))
        compat.alert(self.prefs.d, _("Remove %s?") % acc.jid,
                     _("Ward forgets this account and its local history. The account keeps existing on the server."),
                     [("cancel", _("Cancel"), ""), ("remove", _("Remove"), "destructive")], go)
