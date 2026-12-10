"""Encryption keys: a contact's (or our own) OMEMO devices and OpenPGP keys, with fingerprints, verification by
QR code or link, and trust decisions; device and trust export and import."""

from __future__ import annotations

import contextlib
import logging

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from ..core import uri as urimod
from ..core.models import AccountItem, DeviceItem
from ..i18n import _
from . import compat, lifetime, widgets
from .dialogs import BaseDialog, online_session

log = logging.getLogger("ward.gui")


def qr_texture(text: str, scale: int = 6) -> Gdk.Texture | None:
    """A QR code as a texture, from Ward's own encoder (ward.qr): dark modules on white, with a quiet zone."""
    from .. import qr

    try:
        matrix = qr.qr_matrix(text)
    except qr.QrError:
        return None
    border = 4
    n = len(matrix) + border * 2
    size = n * scale
    rows = []
    for y in range(n):
        line = bytearray()
        for x in range(n):
            my, mx = y - border, x - border
            dark = 0 <= my < len(matrix) and 0 <= mx < len(matrix) and matrix[my][mx]
            line += (b"\x00\x00\x00" if dark else b"\xff\xff\xff") * scale
        rows.extend([bytes(line)] * scale)
    data = GLib.Bytes.new(b"".join(rows))
    return Gdk.MemoryTexture.new(size, size, Gdk.MemoryFormat.R8G8B8, data, size * 3)


def share_dialog(parent: Gtk.Widget, title: str, link: str, description: str = "") -> None:
    d = compat.Dialog(title, 420, -1)
    tv = Adw.ToolbarView()
    tv.add_top_bar(Adw.HeaderBar())
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_start=24, margin_end=24, margin_top=12,
                  margin_bottom=24)
    tex = qr_texture(link)
    pic = None
    if tex is not None:
        pic = Gtk.Picture.new_for_paintable(tex)
        pic.set_size_request(240, 240)
        pic.set_can_shrink(False)
        pic.add_css_class("qr-code")
        pic.set_halign(Gtk.Align.CENTER)
        box.append(pic)
    else:
        box.append(widgets.label(_("This link is too long for a QR code"), ["dim-label"], 0.5, wrap=True))
    if description:
        box.append(widgets.label(description, ["dim-label"], 0.5, wrap=True))
    lbl = Gtk.Label(label=link, selectable=True, wrap=True, css_classes=["fingerprint", "caption"])
    lbl.set_wrap_mode(Pango.WrapMode.CHAR)
    box.append(lbl)
    copy = Gtk.Button(label=_("Copy link"), css_classes=["pill"], halign=Gtk.Align.CENTER)
    copy.connect("clicked", lambda b: widgets.copy_text(b, link))
    box.append(copy)
    tv.set_content(box)
    d.set_child(tv)

    def cleanup() -> None:
        if pic is not None:
            pic.set_paintable(None)
        w = d.widget
        GLib.idle_add(lambda: lifetime.disconnect_all(w) and False)

    d.on_closed(cleanup)
    d.present(parent)


TRUST_CHOICES = (("verified", "VERIFIED", "Verified", "You compared the fingerprint"),
                 ("trusted", "TRUSTED", "Trusted", "Messages go to this device"),
                 ("distrusted", "DISTRUSTED", "Distrusted", "This device gets no messages"))


def _format_device_versions(raw: str) -> str:
    mapping = {
        "pq": _("Ward PQ"),
        "pqxdh": _("Ward PQ"),
        "spqr": _("Ward PQ"),
        "omemo2": _("OMEMO 2"),
        "omemo": _("OMEMO (legacy)"),
        "omemo-legacy": _("OMEMO (legacy)"),
    }
    labels: list[str] = []
    for part in (p.strip() for p in raw.split(",")):
        if not part:
            continue
        lbl = mapping.get(part, part)
        if lbl not in labels:
            labels.append(lbl)
    return ", ".join(labels) if labels else raw


class DevicesDialog(BaseDialog):
    """Devices and keys of one address.  For our own address: this device's fingerprint and QR code, and our
    other devices (which can be removed)."""

    def __init__(self, window, acc: AccountItem, jid: str):
        name = window.core.names.contact_name(acc.id, jid) if jid != acc.jid else _("Your devices")
        super().__init__(window, name, height=640, width=560)
        self.acc = acc
        self.jid = jid
        self.own = jid == acc.jid
        pq = getattr(self.core, "pq", None)
        pq_ok = pq is not None and pq.available
        self.pq_group = None
        self.pq_rows: list[Gtk.Widget] = []
        if pq is not None:
            self.pq_group = self.group(
                _("Ward PQ devices (PQXDH + SPQR)"),
                _("Post-quantum encrypted devices; compare fingerprints then mark the device as verified")
                if pq_ok else _("Post-quantum backend (libward_pq) is not built"),
            )
        self.omemo_group = self.group(_("OMEMO devices"),
                                      _("Compare fingerprints with what the other person's app shows, in person "
                                        "or on a call, then mark the device as verified"))
        self.omemo_rows: list[Gtk.Widget] = []
        omemo_ok = self.core.omemo is not None and self.core.omemo.available
        if not omemo_ok:
            self.omemo_group.set_description(_("Encryption support is not installed yet"))
            install = Adw.ButtonRow(title=_("Install encryption support…")) if hasattr(Adw, "ButtonRow") else \
                Adw.ActionRow(title=_("Install encryption support…"), activatable=True)
            install.connect("activated", lambda *_: window.app.install_encryption(self.dialog))
            self.omemo_group.add(install)
        self.verify_group = self.group(_("Verify with a link"))
        self.verify_group.set_visible(omemo_ok or pq_ok)
        entry = Adw.EntryRow(title=_("Paste an xmpp: link with fingerprints, or scan one"), show_apply_button=True)
        entry.connect("apply", lambda e: self._verify_link(e.get_text()))
        self.verify_group.add(entry)
        if self.own:
            share = Adw.ActionRow(title=_("Show this device's QR code"), activatable=True,
                                  subtitle=_("Scan it with your other devices to verify this one"))
            share.add_suffix(Gtk.Image.new_from_icon_name("ward-qr-symbolic"))
            share.connect("activated", lambda *_: self._share())
            self.verify_group.add(share)
        self.pgp_group = None
        if self.core.pgp is not None and self.core.pgp.enabled:
            self.pgp_group = self.group(_("OpenPGP keys"))
            self.pgp_rows: list[Gtk.Widget] = []
            if not self.own:
                imp = Gtk.Button(icon_name="document-open-symbolic", css_classes=["flat"],
                                 tooltip_text=_("Import their key from a file (for example exported from GPGMan)"))
                imp.connect("clicked", lambda *_: self._import_pgp())
                self.pgp_group.set_header_suffix(imp)
        self._rm_row: Adw.ActionRow | None = None
        if self.own and omemo_ok:
            backup = self.group(_("Backup & Restore"),
                                _("Back up this device's encryption keys before reinstalling Ward or "
                                  "moving to another computer"))
            expd = Adw.ActionRow(title=_("Export this device…"), activatable=True,
                                 subtitle=_("Its OMEMO identity and sessions, in a passphrase-protected file"))
            expd.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
            expd.connect("activated", lambda *_: self._export_device())
            backup.add(expd)
            impd = Adw.ActionRow(title=_("Import a device…"), activatable=True,
                                 subtitle=_("Restore an exported device; use it on one computer only"))
            impd.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
            impd.connect("activated", lambda *_: self._import_device())
            backup.add(impd)
            exp = Adw.ActionRow(title=_("Export trust decisions…"), activatable=True,
                                subtitle=_("A passphrase-protected file to move them to another computer"))
            exp.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
            exp.connect("activated", lambda *_: self._export())
            backup.add(exp)
            imp = Adw.ActionRow(title=_("Import trust decisions…"), activatable=True,
                                subtitle=_("Restore verified and trusted device decisions from a backup"))
            imp.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
            imp.connect("activated", lambda *_: self._import())
            backup.add(imp)

            reset_grp = self.group(_("Maintenance & Reset"),
                                   _("Clean up stale devices or replace this device's encryption keys"))
            rm = Adw.ActionRow(title=_("Remove inactive devices"), activatable=True,
                               subtitle=_("Compare with the server and remove stale keys & bundles"))
            rm.connect("activated", lambda *_: self._remove_inactive())
            reset_grp.add(rm)
            self._rm_row = rm
            cleg = Adw.ActionRow(title=_("Remove legacy OMEMO…"), activatable=True,
                                 subtitle=_("Delete this device's legacy (0.3) keys, bundle and device list entry"))
            cleg.add_css_class("error")
            cleg.connect("activated", lambda *_: self._forget_legacy())
            reset_grp.add(cleg)
            rst = Adw.ActionRow(title=_("Reset OMEMO identity…"), activatable=True,
                                subtitle=_("Start over with a new identity; contacts must verify this device again"))
            rst.add_css_class("error")
            rst.connect("activated", lambda *_: self._reset_identity())
            reset_grp.add(rst)
            if pq_ok:
                rst_pq = Adw.ActionRow(title=_("Reset Ward PQ identity…"), activatable=True,
                                       subtitle=_("Start over with a new post-quantum identity"))
                rst_pq.add_css_class("error")
                rst_pq.connect("activated", lambda *_: self._reset_pq_identity())
                reset_grp.add(rst_pq)
        if not self.own and (omemo_ok or pq_ok):
            tools = self.group(_("Manage"))
            forget = Adw.ActionRow(title=_("Forget encryption keys…"), activatable=True,
                                   subtitle=_("Delete the local devices, trust decisions and sessions for "
                                              "this contact"))
            forget.add_css_class("error")
            forget.connect("activated", lambda *_: self._forget_contact())
            tools.add(forget)
        if self.own and pq_ok and not omemo_ok:
            pq_tools = self.group(_("Reset keys"))
            rst_pq = Adw.ActionRow(title=_("Reset Ward PQ identity…"), activatable=True,
                                   subtitle=_("Start over with a new post-quantum identity"))
            rst_pq.add_css_class("error")
            rst_pq.connect("activated", lambda *_: self._reset_pq_identity())
            pq_tools.add(rst_pq)
        self._load_seq = 0
        self._busy = False
        self._status_revealer = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN)
        status_wrap = Gtk.Box(halign=Gtk.Align.CENTER, margin_top=8, margin_bottom=6)
        status_pill = Gtk.Box(spacing=8, css_classes=["status-pill"])
        self._status_spinner = Adw.Spinner() if hasattr(Adw, "Spinner") else Gtk.Spinner(spinning=False)
        self._status_label = Gtk.Label(label="", css_classes=["caption"])
        status_pill.append(self._status_spinner)
        status_pill.append(self._status_label)
        status_wrap.append(status_pill)
        self._status_revealer.set_child(status_wrap)
        self.view.add_top_bar(self._status_revealer)

        self._ref_btn: Gtk.Button | None = None
        if hasattr(self, "header") and self.header is not None:
            ref_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text=_("Refresh device list from server"))
            ref_btn.connect("clicked", lambda *_: self._force_refresh())
            self.header.pack_end(ref_btn)
            self._ref_btn = ref_btn
        self.refresh()

    def _set_busy(self, busy: bool, text: str = "") -> None:
        self._busy = busy
        if self._ref_btn is not None:
            self._ref_btn.set_sensitive(not busy)
        if self._rm_row is not None:
            self._rm_row.set_sensitive(not busy)
        if busy:
            self._status_label.set_text(text)
            if hasattr(self._status_spinner, "set_spinning"):
                self._status_spinner.set_spinning(True)
            self._status_revealer.set_reveal_child(True)
        else:
            if hasattr(self._status_spinner, "set_spinning"):
                self._status_spinner.set_spinning(False)
            self._status_revealer.set_reveal_child(False)

    def _force_refresh(self) -> None:
        if self._busy:
            return
        self._set_busy(True, _("Refreshing device lists from server…"))

        async def go():
            s = online_session(self.core, self.acc)
            omemo_n = 0
            pq_n = 0
            if self.core.omemo is not None and self.core.omemo.available:
                await self.core.omemo.refresh(s, self.jid, force=True)
                await self.core.omemo.review(s, self.jid)
                omemo_n = len(await self.core.omemo.devices(s, self.jid))
            pq = getattr(self.core, "pq", None)
            if pq is not None and pq.available:
                await pq.refresh_devices(s, self.jid, force=True)
                pq_n = len(await pq.list_devices(s, self.jid, refresh=False))
            return omemo_n, pq_n

        def on_done(res):
            self._set_busy(False)
            omemo_n, pq_n = res
            parts = []
            if pq_n:
                parts.append(_("%d Ward PQ") % pq_n)
            parts.append(_("%d OMEMO") % omemo_n)
            self.toasts.add_toast(Adw.Toast(title=_("Refreshed: %s") % ", ".join(parts)))
            self.refresh()

        def on_err(e):
            self._set_busy(False)
            self.toasts.add_toast(Adw.Toast(title=_("Refresh failed: %s") % e))

        widgets.run(self.toasts, go(), done=on_done, on_error=on_err)

    # ------------------------------------------------------------------ loading
    def refresh(self) -> None:
        self._load_seq += 1
        seq = self._load_seq

        def on_err(e) -> None:
            if seq == self._load_seq and not getattr(self, "_closed", True) and hasattr(self, "omemo_group"):
                self.omemo_group.set_description(widgets.escape(str(e)))

        widgets.run(self.toasts, self._load(seq), on_error=on_err, loads=True)

    async def _load(self, seq: int) -> None:
        devices = None
        pq_devices = None
        session = self.core.sessions.get(self.acc.id)
        if self.core.omemo is not None and self.core.omemo.available:
            if session is not None and session.online and self.core.omemo.ready(session):
                devices = await self.core.omemo.devices(session, self.jid)
        pq = getattr(self.core, "pq", None)
        if pq is not None and pq.available and session is not None:
            pq_devices = await pq.list_devices(session, self.jid, refresh=session.online)
        if seq != self._load_seq or getattr(self, "_closed", True) or not hasattr(self, "omemo_group"):
            return
        keys = None
        if self.pgp_group is not None and not self.own:
            keys = await self.core.pgp.keys(self.acc.id, self.jid)
            if seq != self._load_seq or getattr(self, "_closed", True) or not hasattr(self, "pgp_group"):
                return
        if self.pq_group is not None:
            for r in self.pq_rows:
                lifetime.release(r)
                self.pq_group.remove(r)
            self.pq_rows = []
            if pq is not None and pq.available:
                if pq_devices:
                    for d in sorted(pq_devices, key=lambda d: (not d.this_device, d.inactive, d.device_id)):
                        row = self._device_row(d, session)
                        self.pq_group.add(row)
                        self.pq_rows.append(row)
                else:
                    row = Adw.ActionRow(
                        title=_("No Ward PQ devices"),
                        subtitle=_("Connect to see devices") if session is None else _("No PQ devices advertised"),
                    )
                    self.pq_group.add(row)
                    self.pq_rows.append(row)
        for r in self.omemo_rows:
            lifetime.release(r)
            self.omemo_group.remove(r)
        self.omemo_rows = []
        if self.core.omemo is not None and self.core.omemo.available:
            if session is not None and session.online and devices is not None:
                for d in sorted(devices, key=lambda d: (not d.this_device, d.inactive, d.device_id)):
                    row = self._device_row(d, session)
                    self.omemo_group.add(row)
                    self.omemo_rows.append(row)
                if not devices:
                    row = Adw.ActionRow(title=_("No OMEMO devices"),
                                        subtitle=_("Their app doesn't support OMEMO, or they never used it"))
                    self.omemo_group.add(row)
                    self.omemo_rows.append(row)
            else:
                row = Adw.ActionRow(title=_("Connect to see devices"))
                self.omemo_group.add(row)
                self.omemo_rows.append(row)
        if self.pgp_group is not None:
            for r in self.pgp_rows:
                lifetime.release(r)
                self.pgp_group.remove(r)
            self.pgp_rows = []
            if self.own:
                fp = self.core.pgp.own_key(self.acc.id)
                row = Adw.ActionRow(title=_("Your key") if fp else _("No key chosen"),
                                    subtitle=_("Choose or create one in Preferences > Accounts"))
                if fp:
                    row.set_subtitle(" ".join(fp[i:i + 4] for i in range(0, len(fp), 4)))
                    row.add_css_class("property")
                self.pgp_group.add(row)
                self.pgp_rows.append(row)
            else:
                for k in keys or ():
                    row = self._pgp_row(k)
                    self.pgp_group.add(row)
                    self.pgp_rows.append(row)
                if not keys:
                    row = Adw.ActionRow(title=_("No OpenPGP key"),
                                        subtitle=_("They have not published one; you can import a key file"))
                    self.pgp_group.add(row)
                    self.pgp_rows.append(row)

    def _device_row(self, d: DeviceItem, session) -> Gtk.Widget:
        title = d.label or (_("This device") if d.this_device else _("Device %d") % d.device_id)
        sub = [_format_device_versions(d.versions)] if d.versions else []
        if not d.fingerprint:
            sub.append(_("invalid identity key"))
        if d.this_device:
            sub.append(_("this device"))
        elif d.inactive:
            sub.append(_("inactive"))
        if d.last_used:
            sub.append(_("last used %s") % widgets.relative_seen(d.last_used))
        row = Adw.ExpanderRow(title=widgets.escape(title), subtitle=widgets.escape(" · ".join(sub)))
        if not d.this_device:
            row.add_suffix(widgets.trust_badge(d.trust))
        fp_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_start=12, margin_end=12,
                         margin_top=8, margin_bottom=8)
        if not d.fingerprint:
            fp_box.append(widgets.label(_("This device published an identity key that cannot be used. It may be "
                                          "a buggy or malicious client; messages are not encrypted for it."),
                                        ["dim-label", "error"], wrap=True))
            if self.own and not d.this_device:
                rm = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text=_("Remove this device"),
                                css_classes=["flat"], halign=Gtk.Align.END)
                rm.connect("clicked", lambda *_a, dev=d: self._remove_device(session, dev))
                fp_box.append(rm)
            holder = Gtk.ListBoxRow(activatable=False)
            holder.set_child(fp_box)
            row.add_row(holder)
            return row
        fp_box.append(widgets.fingerprint_widget(d.fingerprint))
        if not d.this_device:
            buttons = Gtk.Box(spacing=6, halign=Gtk.Align.END)
            for key, level, label, tip in TRUST_CHOICES:
                b = Gtk.ToggleButton(label=_(label), active=d.trust == key, tooltip_text=_(tip))
                b.connect("clicked", lambda _b, lv=level, dev=d: self._set_trust(session, dev, lv))
                buttons.append(b)
            if self.own:
                rm = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text=_("Remove this device"),
                                css_classes=["flat"])
                rm.connect("clicked", lambda *_a, dev=d: self._remove_device(session, dev))
                buttons.append(rm)
            fp_box.append(buttons)
        else:
            lbl = Adw.EntryRow(title=_("Name of this device"), text=d.label, show_apply_button=True)
            if d.kind == "pq":
                lbl.connect("apply", lambda e: widgets.run(self.toasts, self.core.pq.set_label(session, e.get_text())))
            else:
                lbl.connect("apply", lambda e: widgets.run(self.toasts, self.core.omemo.set_label(session, e.get_text())))
            lb = Gtk.ListBox(css_classes=["boxed-list"])
            lb.append(lbl)
            fp_box.append(lb)
        holder = Gtk.ListBoxRow(activatable=False)
        holder.set_child(fp_box)
        row.add_row(holder)
        row.set_expanded(d.this_device or d.trust == "undecided")
        return row

    def _pgp_row(self, k: DeviceItem) -> Gtk.Widget:
        row = Adw.ExpanderRow(title=widgets.escape(k.label or _("OpenPGP key")),
                              subtitle=_("published") if k.active else _("not published (imported)"))
        row.add_suffix(widgets.trust_badge(k.trust))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_start=12, margin_end=12, margin_top=8,
                      margin_bottom=8)
        box.append(widgets.fingerprint_widget(k.fingerprint, 4))
        buttons = Gtk.Box(spacing=6, halign=Gtk.Align.END)
        for key, _lv, label, tip in TRUST_CHOICES:
            b = Gtk.ToggleButton(label=_(label), active=k.trust == key, tooltip_text=_(tip))
            b.connect("clicked", lambda _b, t=key, fp=k.fingerprint: self._set_pgp_trust(fp, t))
            buttons.append(b)
        box.append(buttons)
        holder = Gtk.ListBoxRow(activatable=False)
        holder.set_child(box)
        row.add_row(holder)
        return row

    # ------------------------------------------------------------------ actions
    def _set_trust(self, session, d: DeviceItem, level: str) -> None:
        async def go():
            if d.kind == "pq":
                await self.core.pq.trust_device(session, self.jid, d.device_id, level)
            else:
                await self.core.omemo.set_trust(session, self.jid, d.device_id, level)
            for chat in self.core.chats.for_account(self.acc.id):
                self.core.e2e.refresh(chat)
        widgets.run(self.toasts, go(), done=lambda _r: self.refresh())

    def _set_pgp_trust(self, fp: str, trust: str) -> None:
        widgets.run(self.toasts, self.core.pgp.set_trust(self.acc.id, self.jid, fp, trust),
                    done=lambda _r: self.refresh())

    def _remove_device(self, session, d: DeviceItem) -> None:
        def remove_coro():
            if d.kind == "pq":
                return self.core.pq.remove_own_device(session, d.device_id)
            return self.core.omemo.remove_own_device(session, d.device_id)

        compat.alert(self.toasts, _("Remove this device?"),
                     _("It stops getting messages. If it is still in use, it adds itself again when it goes online."),
                     [("cancel", _("Cancel"), ""), ("remove", _("Remove"), "destructive")],
                     lambda r: r == "remove" and widgets.run(self.toasts, remove_coro(),
                                                             done=lambda _r: self.refresh()))

    def _remove_inactive(self) -> None:
        if self._busy:
            return
        self._set_busy(True, _("Checking server & cleaning inactive keys…"))

        async def go():
            s = online_session(self.core, self.acc)
            n = await self.core.omemo.remove_inactive_own_devices(s)
            pq = getattr(self.core, "pq", None)
            if pq is not None and pq.available:
                with contextlib.suppress(Exception):
                    n += await pq.remove_inactive_own_devices(s)
            return n

        def on_done(n: int) -> None:
            self._set_busy(False)
            msg = (
                _("Cleaned up %d inactive devices/bundles") % n
                if n else _("No inactive devices or stale bundles found")
            )
            self.toasts.add_toast(Adw.Toast(title=msg))
            self.refresh()

        def on_err(e) -> None:
            self._set_busy(False)
            self.toasts.add_toast(Adw.Toast(title=_("Cleanup failed: %s") % e))

        widgets.run(self.toasts, go(), done=on_done, on_error=on_err)

    def _forget_legacy(self) -> None:
        def go(resp):
            if resp != "remove":
                return

            async def job():
                s = online_session(self.core, self.acc)
                return await self.core.omemo.forget_legacy(s)

            widgets.run(self.toasts, job(), done=lambda _n: (self.toasts.add_toast(Adw.Toast(
                title=_("Legacy OMEMO removed and turned off"))), self.refresh()))
        compat.alert(self.toasts, _("Remove legacy OMEMO?"),
                     _("Your legacy (OMEMO 0.3) keys, sessions and published bundle are deleted, and legacy "
                       "OMEMO is turned off. Other apps stop seeing a legacy device for this account. Your "
                       "OMEMO 2 device and fingerprint stay the same."),
                     [("cancel", _("Cancel"), ""), ("remove", _("Remove"), "destructive")], go)

    def _reset_identity(self) -> None:
        def go(resp):
            if resp != "reset":
                return

            async def job():
                s = online_session(self.core, self.acc)
                await self.core.omemo.reset_identity(s)

            widgets.run(self.toasts, job(), done=lambda _r: (self.toasts.add_toast(Adw.Toast(
                title=_("New OMEMO identity created"))), self.refresh()))
        compat.alert(self.toasts, _("Reset OMEMO identity?"),
                     _("This deletes this device's encryption keys and sessions and creates a new identity. "
                       "Contacts will see a new device and have to approve it."),
                     [("cancel", _("Cancel"), ""), ("reset", _("Reset"), "destructive")], go)

    def _reset_pq_identity(self) -> None:
        def go(resp):
            if resp != "reset":
                return

            async def job():
                s = self.core.sessions.get(self.acc.id) or online_session(self.core, self.acc)
                await self.core.pq.reset_identity(s)

            widgets.run(self.toasts, job(), done=lambda _r: (self.toasts.add_toast(Adw.Toast(
                title=_("New Ward PQ identity created"))), self.refresh()))
        compat.alert(self.toasts, _("Reset Ward PQ identity?"),
                     _("This deletes this device's post-quantum keys and sessions and creates a new identity."),
                     [("cancel", _("Cancel"), ""), ("reset", _("Reset"), "destructive")], go)

    def _forget_contact(self) -> None:
        def go(resp):
            if resp != "forget":
                return

            async def job():
                s = online_session(self.core, self.acc)
                n = await self.core.omemo.forget_contact(s, self.jid) if self.core.omemo is not None else 0
                pq = getattr(self.core, "pq", None)
                if pq is not None:
                    n += await pq.forget_contact(s, self.jid)
                if self.core.pgp is not None:
                    n += await self.core.pgp.forget_contact(self.acc.id, self.jid)
                return n

            widgets.run(self.toasts, job(), done=lambda _n: (self.toasts.add_toast(Adw.Toast(
                title=_("Encryption keys forgotten"))), self.refresh()))
        compat.alert(self.toasts, _("Forget encryption keys?"),
                     _("The local devices, trust decisions and sessions for %s are deleted. The contact's "
                       "current device list is fetched again the next time you write to them.") % self.jid,
                     [("cancel", _("Cancel"), ""), ("forget", _("Forget"), "destructive")], go)

    def _verify_link(self, text: str) -> None:
        u = urimod.parse_xmpp(text.strip())
        if u is None or (not u.omemo and not u.pq):
            self.error(_("This link has no fingerprints"))
            return

        async def go():
            s = online_session(self.core, self.acc)
            ok = bad = 0
            if u.omemo and self.core.omemo is not None:
                o, b = await self.core.omemo.verify_uri(s, u)
                ok += o
                bad += b
            pq = getattr(self.core, "pq", None)
            if u.pq and pq is not None:
                o, b = await pq.verify_uri(s, u)
                ok += o
                bad += b
            return ok, bad

        def done(res):
            ok, bad = res
            if bad:
                self.error(_("%d fingerprints did not match! Someone may be pretending to be this person.") % bad)
            else:
                self.toasts.add_toast(Adw.Toast(title=_("Verified %d devices") % ok))
            self.refresh()
        widgets.run(self.toasts, go(), done=done)

    def _share(self) -> None:
        async def go():
            s = online_session(self.core, self.acc)
            omemo_fps = {}
            pq_fps = {}
            if self.core.omemo is not None and self.core.omemo.available:
                u = urimod.parse_xmpp(await self.core.omemo.verification_uri(s))
                if u is not None:
                    omemo_fps = u.omemo
            pq = getattr(self.core, "pq", None)
            if pq is not None and pq.available:
                with contextlib.suppress(Exception):
                    u_pq = urimod.parse_xmpp(await pq.verification_uri(s))
                    if u_pq is not None:
                        pq_fps = u_pq.pq
            return urimod.build_xmpp(s.jid, omemo=omemo_fps, pq=pq_fps)
        widgets.run(self.toasts, go(), done=lambda link: share_dialog(self.toasts, _("Verify this device"), link))

    def _import_pgp(self) -> None:
        dialog = Gtk.FileDialog(title=_("Import an OpenPGP key"))

        def done(d, res):
            try:
                f = d.open_finish(res)
            except GLib.Error:
                return
            path = f.get_path() if f is not None else None
            if not path:
                return
            try:
                with open(path, "rb") as fh:
                    data = fh.read()
            except OSError as e:
                self.error(_("Could not read the file: %s") % e)
                return
            widgets.run(self.toasts, self.core.pgp.add_contact_key(self.acc.id, self.jid, data),
                        done=lambda fps: (self.toasts.add_toast(Adw.Toast(title=_("Imported %d keys") % len(fps))),
                                          self.refresh()))
        dialog.open(self.window, None, done)

    def _export_device(self) -> None:
        pw = Adw.PasswordEntryRow(title=_("Passphrase"))
        box = Gtk.ListBox(css_classes=["boxed-list"])
        box.append(pw)

        def go(resp):
            if resp != "export":
                return
            if not pw.get_text():
                self.error(_("Choose a passphrase"))
                return

            async def job():
                s = online_session(self.core, self.acc)
                return await self.core.omemo.export_device(s, pw.get_text())

            def save(blob):
                dialog = Gtk.FileDialog(initial_name="ward-device.warddevice")

                def done(d, res):
                    try:
                        f = d.save_finish(res)
                    except GLib.Error:
                        return
                    if f is not None and f.get_path():
                        try:
                            widgets.write_private(f.get_path(), blob)
                        except OSError as e:
                            self.error(_("Could not save the file: %s") % e)
                            return
                        self.toasts.add_toast(Adw.Toast(title=_("Exported")))
                dialog.save(self.window, None, done)
            widgets.run(self.toasts, job(), done=save)
        compat.alert(self.toasts, _("Export this device"),
                     _("This file holds this device's OMEMO identity and sessions. Anyone with the file and its "
                       "passphrase can read your messages. Use it on one computer only: two copies of one device "
                       "break encryption."),
                     [("cancel", _("Cancel"), ""), ("export", _("Export"), "suggested")], go, extra=box)

    def _import_device(self) -> None:
        dialog = Gtk.FileDialog(title=_("Import a device"))

        def opened(d, res):
            try:
                f = d.open_finish(res)
            except GLib.Error:
                return
            if f is None or not f.get_path():
                return
            try:
                with open(f.get_path(), "rb") as fh:
                    blob = fh.read()
            except OSError as e:
                self.error(_("Could not read the file: %s") % e)
                return
            pw = Adw.PasswordEntryRow(title=_("Passphrase"))
            box = Gtk.ListBox(css_classes=["boxed-list"])
            box.append(pw)

            def go(resp):
                if resp != "import":
                    return

                async def job():
                    s = online_session(self.core, self.acc)
                    await self.core.omemo.import_device(s, blob, pw.get_text())

                def done(_r):
                    self.toasts.add_toast(Adw.Toast(title=_("Device imported")))
                    self.refresh()
                widgets.run(self.toasts, job(), done=done)
            compat.alert(self.toasts, _("Import a device"),
                         _("This replaces this device's current OMEMO identity and sessions. Use the file on one "
                           "computer only: two copies of one device break encryption."),
                         [("cancel", _("Cancel"), ""), ("import", _("Import"), "destructive")], go, extra=box)
        dialog.open(self.window, None, opened)

    def _export(self) -> None:
        pw = Adw.PasswordEntryRow(title=_("Passphrase"))
        box = Gtk.ListBox(css_classes=["boxed-list"])
        box.append(pw)

        def go(resp):
            if resp != "export" or not pw.get_text():
                return

            async def job():
                return await self.core.omemo.export_trust(pw.get_text())

            def save(blob):
                dialog = Gtk.FileDialog(initial_name="ward-trust.wardtrust")

                def done(d, res):
                    try:
                        f = d.save_finish(res)
                    except GLib.Error:
                        return
                    if f is not None and f.get_path():
                        try:
                            widgets.write_private(f.get_path(), blob)
                        except OSError as e:
                            self.toasts.add_toast(Adw.Toast(title=_("Could not save file: %s") % e.strerror))
                            return
                        self.toasts.add_toast(Adw.Toast(title=_("Exported")))
                dialog.save(self.window, None, done)
            widgets.run(self.toasts, job(), done=save)
        compat.alert(self.toasts, _("Export trust decisions"), _("Choose a passphrase for the file"),
                     [("cancel", _("Cancel"), ""), ("export", _("Export"), "suggested")], go, extra=box)

    def _import(self) -> None:
        dialog = Gtk.FileDialog(title=_("Import trust decisions"))

        def opened(d, res):
            try:
                f = d.open_finish(res)
            except GLib.Error:
                return
            if f is None or not f.get_path():
                return
            try:
                with open(f.get_path(), "rb") as fh:
                    blob = fh.read()
            except OSError as e:
                self.toasts.add_toast(Adw.Toast(title=_("Could not read file: %s") % e.strerror))
                return
            pw = Adw.PasswordEntryRow(title=_("Passphrase"))
            box = Gtk.ListBox(css_classes=["boxed-list"])
            box.append(pw)
            compat.alert(self.toasts, _("Import trust decisions"), _("Enter the file's passphrase"),
                         [("cancel", _("Cancel"), ""), ("import", _("Import"), "suggested")],
                         lambda r: r == "import" and widgets.run(
                             self.toasts, self.core.omemo.import_trust(blob, pw.get_text()),
                             done=lambda n: (self.toasts.add_toast(Adw.Toast(title=_("Imported %d decisions") % n)),
                                             self.refresh())), extra=box)
        dialog.open(self.window, None, opened)
