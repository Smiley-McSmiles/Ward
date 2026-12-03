"""Core: everything Ward knows and does, without any Gtk.  The interface holds one Core and binds to its models.

    core = Core(); await core.start()          # opens the database, loads accounts/contacts/chats, connects
    core.accounts.store, core.chats.store       # Gio.ListModels for the sidebar
    await core.chats.open_messages(chat)        # a MessageList for the conversation view
    await core.messaging.send_text(chat, text)  # ... and so on through the services
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from gi.repository import Gio, GLib, GObject

from .. import aio, util
from ..i18n import N_, _
from ..settings import Settings
from . import secrets
from .accounts import Accounts
from .admin import AdminService
from .calls.service import CallService
from .chat import ChatService
from .chats import Chats
from .disco import DiscoService
from .e2e import E2E
from .files import FileService
from .history import HistoryService
from .models import AccountItem, ChatItem, ContactItem
from .muc import MucService
from .names import Names
from .notify import Notifier
from .pep import Pep
from .requests import Requests
from .roster import RosterService
from .session import AccountSession
from .storage.db import Database
from .turn import TurnService

log = logging.getLogger("ward.core")

ERRORS = {
    "service-unavailable": N_("The recipient's server does not accept this"),
    "recipient-unavailable": N_("The recipient is not available"),
    "item-not-found": N_("This address does not exist"),
    "remote-server-not-found": N_("The recipient's server could not be found"),
    "remote-server-timeout": N_("The recipient's server did not answer"),
    "forbidden": N_("You are not allowed to do this"),
    "not-acceptable": N_("The message was not accepted"),
    "policy-violation": N_("The server refused this because of its rules"),
    "resource-constraint": N_("The server is too busy right now"),
    "not-allowed": N_("This is not allowed"),
    "feature-not-implemented": N_("This is not supported"),
}


class Core(GObject.Object):
    __gsignals__ = {
        "session-added": (GObject.SignalFlags.RUN_LAST, None, (object,)),
        "cert-problem": (GObject.SignalFlags.RUN_LAST, None, (object, object)),   # account, CertInfo
        "online": (GObject.SignalFlags.RUN_LAST, None, (object, bool)),           # account, resumed
        "omemo-ready": (GObject.SignalFlags.RUN_LAST, None, ()),                  # Core.omemo is set (or failed)
        "pre-quantum-chat": (GObject.SignalFlags.RUN_LAST, None, (object, str, str)),  # chat_or_none, jid, protocol
    }

    def __init__(self, settings: Settings | None = None, db: Database | None = None, connect: bool = True):
        super().__init__()
        self.settings = settings or Settings()
        self.db = db or Database()
        self.connect_on_start = connect
        self.sessions: dict[int, AccountSession] = {}
        self._tasks: set[asyncio.Task] = set()
        self.own_devices: dict[int, dict] = {}
        self.active_chat: ChatItem | None = None
        self.window_focused = False
        self.window_visible = True
        self.started = False

        self.accounts = Accounts(self.db)
        self.turn = TurnService(self)
        self.pep = Pep(self)
        self.roster = RosterService(self)
        self.chats = Chats(self)
        self.requests = Requests(self)
        self.names = Names(self)
        self.calls = CallService(self)
        self.messaging = ChatService(self)
        self.history = HistoryService(self)
        self.disco = DiscoService(self)
        self.muc = MucService(self)
        self.files = FileService(self)
        self.e2e = E2E(self)
        self.admin = AdminService(self)
        self.notifier = Notifier(self)
        self.omemo = None
        self.omemo_error = ""
        self._omemo_loaded = False
        self.pgp = None
        try:
            from .pgp.service import PgpService

            self.pgp = PgpService(self)
        except Exception as e:
            log.info("OpenPGP unavailable: %s", e)
        self.pq = None
        try:
            from .pq.service import PqService

            self.pq = PqService(self)
        except Exception as e:
            log.info("Ward PQ unavailable: %s", e)
        self.accounts.connect("removed", lambda _a, acc: aio.spawn(self._account_removed(acc)))
        self._monitor: Any = None
        self._monitor_handler: int = 0
        self._dbus_bus: Any = None
        self._dbus_sub: int = 0
        self._sleep_retry_source: int = 0
        self._shutting_down = False
        self._prequantum_warned: set[tuple[int, str]] = set()
        self.settings.connect("changed", self._on_setting_changed)

    @property
    def contacts(self):
        return self.roster.contacts

    # ================================================================== lifecycle
    async def start(self) -> None:
        if self.started:
            return
        await aio.run_in_thread(self.db.open)
        if self.pq is not None:
            await self.pq.load_cache()
        await self.load_omemo()
        await self.accounts.load()
        await self.roster.contacts.load()
        await self.chats.load()
        await self.requests.load()
        for chat in self.chats.items():
            self.e2e.refresh(chat)
        self.started = True
        self._watch_network()
        if self.connect_on_start:
            for acc in self.accounts.list():
                if acc.enabled and acc.option("autoconnect"):
                    aio.spawn(self.connect_account(acc))
        self._track(aio.spawn(self._retention()))

    async def load_omemo(self) -> None:
        """Create the OMEMO service once its libraries have loaded.  The application starts that import in the
        background while it builds the window (it takes about 170 ms), so this normally waits for nothing."""
        if self._omemo_loaded:
            return
        self._omemo_loaded = True
        from .omemo import preload, result

        await aio.run_in_thread(preload().join)
        module, error = result()
        if module is None:
            from .. import deps

            self.omemo_error = "; ".join("%s: %s" % kv for kv in deps.IMPORT_ERRORS.items()) or \
                ("%s: %s" % (type(error).__name__, error) if error is not None else "OMEMO is not installed")
            log.warning("OMEMO unavailable: %s", self.omemo_error)
            self.emit("omemo-ready")
            return
        try:
            self.omemo = module.OmemoService(self)
        except Exception as e:  # missing libraries: encryption shows as unavailable, everything else works
            from .. import deps

            self.omemo_error = "; ".join("%s: %s" % kv for kv in deps.IMPORT_ERRORS.items()) or \
                "%s: %s" % (type(e).__name__, e)
            log.warning("OMEMO unavailable: %s", self.omemo_error)
        self.emit("omemo-ready")

    def _track(self, task: asyncio.Task) -> None:
        """Work that uses the database: shutdown waits for it to stop before closing it."""
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def shutdown(self) -> None:
        self._shutting_down = True
        if self._monitor is not None and self._monitor_handler:
            with contextlib.suppress(Exception):
                self._monitor.disconnect(self._monitor_handler)
            self._monitor_handler = 0
        self._monitor = None
        if self._dbus_bus is not None and self._dbus_sub:
            with contextlib.suppress(Exception):
                self._dbus_bus.signal_unsubscribe(self._dbus_sub)
            self._dbus_sub = 0
        self._dbus_bus = None
        if self._sleep_retry_source:
            with contextlib.suppress(Exception):
                GLib.source_remove(self._sleep_retry_source)
            self._sleep_retry_source = 0
        self.calls.shutdown()
        sessions = list(self.sessions.values())
        if sessions:
            await asyncio.gather(
                *(asyncio.wait_for(s.stop(), 4) for s in sessions),
                return_exceptions=True,
            )
        self.sessions.clear()
        # login steps still running, and the message workers: stopped before the database closes under them
        for aid in list(self.messaging.workers):
            self.messaging.detach(aid)
        self.messaging.clear_timers()
        self.chats.clear_timers()
        self.muc.clear_timers()
        if self.omemo is not None:
            self.omemo.shutdown()
        if self.pq is not None:
            self.pq.shutdown()
        self.active_chat = None
        self.own_devices.clear()
        self._prequantum_warned.clear()
        pending = [t for t in self._tasks if not t.done()]
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self.settings.flush()
        await aio.run_in_thread(self.db.close)
        self.started = False

    def _watch_network(self) -> None:
        try:
            self._monitor = Gio.NetworkMonitor.get_default()
            self._monitor_handler = self._monitor.connect("network-changed", self._on_network_changed)
        except Exception:
            self._monitor = None
            self._monitor_handler = 0
        # logind / elogind: reconnect right after the machine wakes up
        self._track(aio.spawn(self._watch_sleep()))

    async def _watch_sleep(self) -> None:
        with contextlib.suppress(Exception):
            bus = await aio.gio_call(Gio.bus_get, Gio.bus_get_finish, Gio.BusType.SYSTEM, None)
            if self._shutting_down:
                return
            self._dbus_bus = bus
            self._dbus_sub = bus.signal_subscribe(
                "org.freedesktop.login1",
                "org.freedesktop.login1.Manager",
                "PrepareForSleep",
                "/org/freedesktop/login1",
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_sleep,
            )

    def _on_network_changed(self, monitor, available: bool) -> None:
        if available:
            for s in self.sessions.values():
                s.retry_now()

    def _on_sleep(self, conn, sender, path, iface, signal, params) -> None:
        going_to_sleep = params.unpack()[0]
        if not going_to_sleep:
            if self._sleep_retry_source:
                with contextlib.suppress(Exception):
                    GLib.source_remove(self._sleep_retry_source)
            self._sleep_retry_source = GLib.timeout_add_seconds(2, self._retry_all)

    def _retry_all(self) -> bool:
        self._sleep_retry_source = 0
        for s in self.sessions.values():
            s.retry_now()
        return False

    # ================================================================== sessions
    def session_for(self, acc: AccountItem) -> AccountSession:
        s = self.sessions.get(acc.id)
        if s is not None:
            return s
        handlers = {}
        for svc in (self.roster, self.omemo, self.pgp, self.calls):
            for key, meth in (getattr(svc, "iq_handlers", None) or {}).items():
                handlers[key] = getattr(svc, meth)
        s = AccountSession(acc, self.settings, handlers)
        s.xmpp = s._make_client()
        self.sessions[acc.id] = s
        self.pep.attach(s)
        self.roster.attach(s)
        self.messaging.attach(s)
        self.muc.attach(s)
        self.calls.attach(s)
        for svc in (self.omemo, self.pgp, self.pq):
            if svc is not None:
                svc.attach(s)
        s.connect("online", lambda sess, resumed: self._track(aio.spawn(self._on_online(sess, resumed))))
        s.connect("offline", lambda sess: self._on_offline(sess))
        s.connect("cert-problem", lambda sess, info: self.emit("cert-problem", sess.account, info))
        self.emit("session-added", s)
        return s

    async def connect_account(self, acc: AccountItem, password: str | None = None) -> AccountSession:
        s = self.session_for(acc)
        await s.start(password)
        return s

    async def disconnect_account(self, acc: AccountItem) -> None:
        s = self.sessions.get(acc.id)
        if s is not None:
            await s.stop()

    async def _on_online(self, session: AccountSession, resumed: bool) -> None:
        acc = session.account
        acc.step = "syncing"
        steps = [self.disco.on_online, self.roster.on_online]
        for step in steps:
            try:
                await step(session, resumed)
            except Exception:
                log.exception("login step %s failed", getattr(step, "__qualname__", step))
        if not resumed:
            with contextlib.suppress(Exception):
                self.roster.send_initial_presence(session)
        session.enable_keepalive()
        if not self.window_visible:
            session.set_inactive(True)
        later: list[tuple[str, Callable[[], Awaitable[None]]]] = [
            ("messages", lambda: self.messaging.on_online(session, resumed)),
            ("admin", lambda: self.admin.on_online(session, resumed))]
        if not resumed:
            later += [("blocklist", lambda: self.roster.fetch_blocklist(session)),
                      ("profile", lambda: self.roster.fetch_own_profile(session))]
        for name, svc in (("omemo", self.omemo), ("pq", self.pq), ("openpgp", self.pgp)):
            if svc is not None:
                later.append((name, functools.partial(svc.on_online, session, resumed)))
        later += [("history", lambda: self.history.on_online(session, resumed)),
                  ("groups", lambda: self.muc.on_online(session, resumed))]
        for name, run in later:
            try:
                await run()
            except Exception:
                log.exception("login step %s failed", name)
        acc.step = ""
        for chat in self.chats.for_account(acc.id):
            self.e2e.refresh(chat)
        self.emit("online", acc, resumed)

    def _on_offline(self, session: AccountSession) -> None:
        self.calls.account_offline(session.account.id)
        self.muc.on_offline(session)
        for c in self.roster.contacts.for_account(session.account.id):
            if c.resources:
                c.resources.clear()
                c.update(show="offline", status="")
                self.on_contact_presence(session.account, c)
        for chat in self.chats.for_account(session.account.id):
            if chat.typing:
                chat.typing = ""

    # ================================================================== accounts
    async def add_account(self, jid: str, password: str, store_mode: str = "keyring", options: dict | None = None,
                          connect: bool = True) -> AccountItem:
        acc = await self.accounts.add(jid, password, store_mode, options)
        if connect:
            await self.connect_account(acc, password)
        return acc

    async def remove_account(self, acc: AccountItem) -> None:
        s = self.sessions.pop(acc.id, None)
        if s is not None:
            await s.stop()
        self.messaging.detach(acc.id)
        self.calls.detach(acc.id)
        await self.accounts.remove(acc)

    async def _account_removed(self, acc: AccountItem) -> None:
        self._prequantum_warned = {k for k in self._prequantum_warned if k[0] != acc.id}
        await self.chats.remove_account(acc.id)
        self.roster.drop_account(acc.id)
        await self.requests.drop_account(acc.id)
        self.muc.drop_account(acc.id)
        self.turn.clear(acc.id)
        self.admin.commands.pop(acc.id, None)
        self.own_devices.pop(acc.id, None)
        if self.omemo is not None:
            self.omemo.drop_account(acc.id)
        if self.pq is not None:
            self.pq.drop_account(acc.id)
        if self.pgp is not None:
            self.pgp.drop_account(acc.id)

    async def set_enabled(self, acc: AccountItem, enabled: bool) -> None:
        await self.accounts.set_enabled(acc, enabled)
        if enabled:
            await self.connect_account(acc)
        else:
            await self.disconnect_account(acc)

    async def set_presence(self, acc: AccountItem, show: str, status: str | None = None) -> None:
        acc.show = show
        if status is not None:
            acc.status = status
        await self.accounts.set_option(acc, "_show", show)
        await self.accounts.set_option(acc, "_status", acc.status)
        s = self.sessions.get(acc.id)
        if show == "offline":
            if s is not None:
                await s.stop()
            return
        if s is None or not s.wanted:
            await self.connect_account(acc)
            return
        if s.online:
            s.send_presence(show=show, status=acc.status)
            for (aid, jid), room in self.muc.rooms.items():
                if aid == acc.id and room.joined:
                    s.send_presence(show=show, status=acc.status, to="%s/%s" % (jid, room.nick))

    async def reconnect(self, acc: AccountItem) -> None:
        """After connection settings changed."""
        s = self.sessions.pop(acc.id, None)
        if s is not None:
            await s.stop()
            self.messaging.detach(acc.id)
        if acc.enabled:
            await self.connect_account(acc)

    async def provide_password(self, acc: AccountItem, password: str, remember: bool = True) -> None:
        if remember:
            try:
                await secrets.store(acc.jid, password, acc.option("store_password"))
            except secrets.KeyringUnavailable:
                secrets.remember_for_session(acc.jid, password)
        else:
            secrets.remember_for_session(acc.jid, password)
        s = self.session_for(acc)
        s.password = password
        await s.start(password)

    # ================================================================== window state
    def set_active_chat(self, chat: ChatItem | None) -> None:
        self.active_chat = chat
        if chat is not None and self.window_focused:
            aio.spawn(self.messaging.mark_read(chat))
            self.notifier.chat_read(chat)

    def set_window_state(self, focused: bool, visible: bool) -> None:
        was_visible = self.window_visible
        self.window_focused = focused
        self.window_visible = visible
        if was_visible != visible:
            for s in self.sessions.values():
                s.set_inactive(not visible)
            if not visible:
                self.chats.trim_inactive(keep=60, max_lists=4)
        if focused and self.active_chat is not None:
            aio.spawn(self.messaging.mark_read(self.active_chat))
            self.notifier.chat_read(self.active_chat)

    def is_viewing(self, chat: ChatItem) -> bool:
        return self.active_chat is chat and self.window_visible

    # ================================================================== small helpers for services
    def my_nick(self, chat: ChatItem) -> str:
        return self.muc.my_nick(chat)

    def my_reaction_id(self, chat: ChatItem) -> str:
        acc = self.accounts.get(chat.account_id)
        return acc.jid if acc is not None else ""

    def describe_error(self, condition: str) -> str:
        return _(ERRORS[condition]) if condition in ERRORS else _("Failed (%s)") % condition

    def on_contact_presence(self, acc: AccountItem, contact: ContactItem) -> None:
        chat = self.chats.find(acc.id, contact.jid, "chat")
        if chat is not None:
            chat.update(show=contact.show, avatar=contact.avatar)
            if contact.show == "offline" and chat.typing:
                chat.typing = ""
                self.messaging.cancel_typing(chat.id)

    async def open_chat(self, acc: AccountItem, jid: str) -> ChatItem:
        jid = util.bare(jid)
        chat = await self.chats.get_or_create(acc.id, jid, "chat", name=self.names.contact_name(acc.id, jid))
        contact = self.roster.contacts.get(acc.id, jid)
        if contact is not None:
            chat.update(show=contact.show, avatar=contact.avatar)
        self.e2e.refresh(chat)
        return chat

    def _on_setting_changed(self, _settings, key: str) -> None:
        if key in ("encryption.protocol", "encryption.default", "encryption.legacy_omemo"):
            for chat in self.chats.items():
                self.e2e.refresh(chat)

    def notify_pre_quantum(self, account_id: int, jid: str, protocol: str, chat=None) -> bool:
        """Emit 'pre-quantum-chat' once per newly initiated pre-quantum contact or chat request."""
        if protocol not in ("omemo", "omemo2"):
            return False
        bare = util.bare(jid)
        key = (account_id, bare)
        if key in self._prequantum_warned:
            return False
        if chat is None:
            chat = self.chats.find(account_id, bare, "chat")
        if chat is not None and chat.options.get("prequantum_warned"):
            self._prequantum_warned.add(key)
            return False
        self._prequantum_warned.add(key)
        if chat is not None:
            chat.options["prequantum_warned"] = True
            if self.db.is_open:
                with contextlib.suppress(RuntimeError):
                    asyncio.get_running_loop()
                    self._track(aio.spawn(self.chats.save(chat, "options")))
        self.emit("pre-quantum-chat", chat, bare, protocol)
        return True

    async def accept_request(self, acc: AccountItem, jid: str) -> None:
        bare = util.bare(jid)
        req = self.requests.find(acc.id, bare)
        s = self.sessions.get(acc.id)
        if s is not None and s.online:
            c = self.roster.contacts.get(acc.id, jid)
            if c is None or not c.in_roster:
                await self.roster.add_contact(s, jid)
            self.roster.accept(s, jid)
        chat = self.chats.find(acc.id, bare, "chat")
        if chat is not None and chat.is_request:
            await self.chats.set_flags(chat, is_request=False)
        proto = req.encryption if req is not None else ""
        if not proto and chat is not None and self.db.is_open:
            last = await self.db.fetchone(
                "SELECT encryption FROM messages WHERE chat_id = ? AND outgoing = 0 ORDER BY id DESC LIMIT 1",
                (chat.id,),
            )
            if last is not None and last["encryption"] in ("omemo", "omemo2"):
                proto = last["encryption"]
        await self.requests.remove(acc.id, jid)
        if proto in ("omemo", "omemo2"):
            self.notify_pre_quantum(acc.id, bare, proto, chat=chat)

    async def decline_request(self, acc: AccountItem, jid: str, block: bool = False, spam: bool = False) -> None:
        s = self.sessions.get(acc.id)
        if s is not None and s.online:
            self.roster.decline(s, jid)
            if block or spam:
                with contextlib.suppress(Exception):
                    await self.roster.block(s, jid, report_spam=spam)
        chat = self.chats.find(acc.id, util.bare(jid), "chat")
        if chat is not None and chat.is_request:
            await self.chats.delete(chat)
        await self.requests.remove(acc.id, jid)

    async def _retention(self) -> None:
        """Delete local history older than the account's (or a chat's) retention, once a day."""
        while True:
            for acc in self.accounts.list():
                days = int(acc.option("retention_days") or 0)
                if days:
                    with contextlib.suppress(Exception):
                        await self.chats.apply_retention(None, days, acc.id)
            for chat in self.chats.items():
                days = int(chat.options.get("retention_days") or 0)
                if days:
                    with contextlib.suppress(Exception):
                        await self.chats.apply_retention(chat, days)
            with contextlib.suppress(Exception):
                await self.files.enforce_limits()
            await asyncio.sleep(24 * 3600)
