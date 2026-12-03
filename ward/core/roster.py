"""Contacts, presence and subscriptions (RFC 6121), blocking (XEP-0191) and spam reports (XEP-0377), nicknames
(XEP-0172) and avatars (XEP-0084 with the vCard fallback of XEP-0153).

The roster is kept in the database with roster versioning, so large contact lists load instantly on reconnect.
Subscription jargon never reaches the interface: ContactItem has sees_us / we_see, and requests show up in the
Requests section."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from xml.etree import ElementTree as ET

from gi.repository import Gio, GObject

from .. import aio, paths, util
from .models import ContactItem
from .pep import Pep
from .stanzas import NS_CLIENT, parse_stamp

log = logging.getLogger("ward.roster")

NS_ROSTER = "jabber:iq:roster"
NS_BLOCKING = "urn:xmpp:blocking"
NS_REPORTING = "urn:xmpp:reporting:1"
NS_NICK = "http://jabber.org/protocol/nick"
NS_AVATAR_META = "urn:xmpp:avatar:metadata"
NS_AVATAR_DATA = "urn:xmpp:avatar:data"
NS_VCARD = "vcard-temp"
NS_VCARD_UPDATE = "vcard-temp:x:update"
NS_IDLE = "urn:xmpp:idle:1"
NS_CAPS = "http://jabber.org/protocol/caps"
NS_MUC_USER = "http://jabber.org/protocol/muc#user"
NS_MUC = "http://jabber.org/protocol/muc"


def now_ms() -> int:
    return int(time.time() * 1000)


class Contacts(GObject.Object):
    """Every contact of every account (the Contacts page filters by account)."""
    __gsignals__ = {
        "added": (GObject.SignalFlags.RUN_LAST, None, (object,)),
        "removed": (GObject.SignalFlags.RUN_LAST, None, (object,)),
        "changed": (GObject.SignalFlags.RUN_LAST, None, (object,)),
    }

    def __init__(self, db):
        super().__init__()
        self.db = db
        self.store = Gio.ListStore.new(ContactItem)
        self.by_key: dict[tuple[int, str], ContactItem] = {}

    def get(self, account_id: int, jid: str) -> ContactItem | None:
        return self.by_key.get((account_id, util.bare(jid)))

    def for_account(self, account_id: int) -> list[ContactItem]:
        return [c for (a, _j), c in self.by_key.items() if a == account_id]

    async def load(self) -> None:
        def scan_avatars() -> set[str]:
            d = paths.avatars_cache()
            if not os.path.isdir(d):
                return set()
            with contextlib.suppress(OSError):
                return set(os.listdir(d))
            return set()

        avatar_files = await aio.run_in_thread(scan_avatars)
        db_rows = await self.db.fetchall("SELECT * FROM contacts")
        self.store.remove_all()
        self.by_key.clear()
        av_dir = paths.avatars_cache()
        items = [self._from_row(r, avatar_files, av_dir) for r in db_rows]
        for c in items:
            self.by_key[(c.account_id, c.jid)] = c
        self.store.splice(0, 0, items)

    @staticmethod
    def _from_row(r, avatar_files: set[str] | None = None, av_dir: str = "") -> ContactItem:
        c = ContactItem(id=r["id"], account_id=r["account_id"], jid=r["jid"], roster_name=r["name"],
                        nickname=r["nickname"], pep_nick=r["pep_nick"], subscription=r["subscription"], ask=r["ask"],
                        in_roster=bool(r["in_roster"]), avatar_hash=r["avatar_hash"], blocked=bool(r["blocked"]),
                        is_gateway=bool(r["is_gateway"]), last_seen=r["last_seen"] or 0)
        try:
            c.set_groups(json.loads(r["groups"] or "[]"))
        except ValueError:
            pass
        if c.avatar_hash:
            if avatar_files is None:
                p = avatar_path(c.avatar_hash)
                if p and os.path.exists(p):
                    c.avatar = p
            else:
                clean = _valid_sha1(c.avatar_hash)
                fname = clean + ".img" if clean else ""
                if fname and fname in avatar_files:
                    c.avatar = os.path.join(av_dir, fname)
        c.refresh_name()
        return c

    async def ensure(self, account_id: int, jid: str, in_roster: bool = False) -> ContactItem:
        jid = util.bare(jid)
        c = self.get(account_id, jid)
        if c is not None:
            return c

        def job(conn):
            conn.execute("INSERT OR IGNORE INTO contacts (account_id, jid, in_roster) VALUES (?, ?, ?)",
                         (account_id, jid, int(in_roster)))
            return conn.execute("SELECT * FROM contacts WHERE account_id = ? AND jid = ?", (account_id, jid)).fetchone()

        row = await self.db.run(job)
        c = self.get(account_id, jid)
        if c is not None:
            return c
        c = self._from_row(row)
        self.by_key[(account_id, jid)] = c
        self.store.append(c)
        self.emit("added", c)
        return c

    async def save(self, c: ContactItem) -> None:
        await self.db.execute(
            "UPDATE contacts SET name = ?, nickname = ?, pep_nick = ?, groups = ?, subscription = ?, ask = ?, "
            "in_roster = ?, avatar_hash = ?, blocked = ?, is_gateway = ?, last_seen = ? "
            "WHERE account_id = ? AND jid = ?",
            (c.roster_name, c.nickname, c.pep_nick, json.dumps(c.groups), c.subscription, c.ask, int(c.in_roster),
             c.avatar_hash, int(c.blocked), int(c.is_gateway), c.last_seen or None, c.account_id, c.jid))
        c.refresh_name()
        self.emit("changed", c)

    def drop(self, account_id: int) -> None:
        dropped = [key for key in self.by_key if key[0] == account_id]
        if not dropped:
            return
        for key in dropped:
            self.by_key.pop(key, None)
        for i in range(self.store.get_n_items() - 1, -1, -1):
            c = self.store.get_item(i)
            if c is not None and c.account_id == account_id:
                self.store.remove(i)


_SHA1_RE = re.compile(r"^[0-9a-f]{40}$")


def _valid_sha1(sha1: str) -> str:
    clean = (sha1 or "").strip().lower()
    return clean if _SHA1_RE.fullmatch(clean) else ""


def avatar_path(sha1: str) -> str:
    clean = _valid_sha1(sha1)
    if not clean:
        return ""
    return os.path.join(paths.avatars_cache(), clean + ".img")


def save_avatar(data: bytes) -> tuple[str, str]:
    sha1 = hashlib.sha1(data).hexdigest()
    p = avatar_path(sha1)
    if not os.path.exists(p):
        cache_dir = paths.ensure(paths.avatars_cache())
        fd, tmp = tempfile.mkstemp(dir=cache_dir, prefix=sha1 + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp, p)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
    return sha1, p


class RosterService(GObject.Object):
    __gsignals__ = {
        # (account, jid, kind) kind: subscribe (a request) | subscribed | unsubscribed
        "subscription": (GObject.SignalFlags.RUN_LAST, None, (object, str, str)),
    }

    def __init__(self, core):
        super().__init__()
        self.core = core
        self.contacts = Contacts(core.db)
        self.blocklist_supported: dict[int, bool] = {}
        self._vcard_fetching: set[tuple[int, str]] = set()
        self._bad_vcard_hashes: dict[tuple[int, str], str] = {}
        core.pep.register(NS_AVATAR_META, self._on_avatar_meta)
        core.pep.register(NS_NICK, self._on_nick)

    iq_handlers = {(NS_ROSTER, "query"): "_on_roster_push", (NS_BLOCKING, "block"): "_on_block_push",
                   (NS_BLOCKING, "unblock"): "_on_block_push"}

    def attach(self, session) -> None:
        session.connect("presence", lambda s, el: self._on_presence(s, el))

    def drop_account(self, account_id: int) -> None:
        self.contacts.drop(account_id)
        self.blocklist_supported.pop(account_id, None)
        for k in [k for k in self._vcard_fetching if k[0] == account_id]:
            self._vcard_fetching.discard(k)
        for k in [k for k in self._bad_vcard_hashes if k[0] == account_id]:
            self._bad_vcard_hashes.pop(k, None)

    # ================================================================== roster
    async def on_online(self, session, resumed: bool) -> None:
        if resumed:
            return
        await self.fetch_roster(session)

    async def fetch_roster(self, session) -> None:
        acc = session.account
        ver_key = "roster_ver:%d" % acc.id
        versioning = "rosterver" in getattr(session.xmpp, "features", set())
        ver = (await self.core.db.kv_get(ver_key, "")) if versioning else None
        q = ET.Element("{%s}query" % NS_ROSTER)
        if ver is not None:
            q.set("ver", ver)
        res = await session.iq("get", None, q)
        query = res.find("{%s}query" % NS_ROSTER)
        if query is None:
            return  # unchanged since our version: pushes will follow
        items = {util.bare(i.get("jid", "")): i for i in query.findall("{%s}item" % NS_ROSTER) if i.get("jid")}
        parsed: list[tuple[str, str, str, str, list[str], bool]] = []
        for jid, item in items.items():
            sub = item.get("subscription", "none")
            clean_sub = sub if sub in ("none", "to", "from", "both") else "none"
            groups = [g.text or "" for g in item.findall("{%s}group" % NS_ROSTER) if g.text]
            parsed.append((jid, sub, clean_sub, item.get("ask", ""), groups, item.get("name", "")))
        stale_contacts = [c for c in self.contacts.for_account(acc.id) if c.in_roster and c.jid not in items]
        new_ver = query.get("ver")

        def job(conn):
            inserted_rows = []
            for jid, sub, clean_sub, ask, groups, rname in parsed:
                in_roster = 0 if sub == "remove" else 1
                sub_val = "none" if sub == "remove" else clean_sub
                ask_val = "" if sub == "remove" else ask
                gw = int("@" not in jid) if sub != "remove" else 0
                grp_json = json.dumps(groups) if sub != "remove" else "[]"
                existing = self.contacts.get(acc.id, jid)
                if existing is None:
                    conn.execute(
                        "INSERT OR IGNORE INTO contacts (account_id, jid, in_roster) VALUES (?, ?, ?)",
                        (acc.id, jid, in_roster),
                    )
                    if sub == "remove":
                        conn.execute(
                            "UPDATE contacts SET in_roster = 0, subscription = 'none', ask = '' "
                            "WHERE account_id = ? AND jid = ?",
                            (acc.id, jid),
                        )
                    else:
                        conn.execute(
                            "UPDATE contacts SET name = ?, groups = ?, subscription = ?, ask = ?, "
                            "in_roster = 1, is_gateway = ? WHERE account_id = ? AND jid = ?",
                            (rname, grp_json, sub_val, ask_val, gw, acc.id, jid),
                        )
                    row = conn.execute(
                        "SELECT * FROM contacts WHERE account_id = ? AND jid = ?", (acc.id, jid)
                    ).fetchone()
                    if row is not None:
                        inserted_rows.append((row, groups))
                else:
                    if sub == "remove":
                        conn.execute(
                            "UPDATE contacts SET in_roster = 0, subscription = 'none', ask = '' "
                            "WHERE account_id = ? AND jid = ?",
                            (acc.id, jid),
                        )
                    else:
                        conn.execute(
                            "UPDATE contacts SET name = ?, groups = ?, subscription = ?, ask = ?, "
                            "in_roster = 1, is_gateway = ? WHERE account_id = ? AND jid = ?",
                            (rname, grp_json, sub_val, ask_val, gw, acc.id, jid),
                        )
            for c in stale_contacts:
                conn.execute(
                    "UPDATE contacts SET in_roster = 0, subscription = 'none', ask = '' "
                    "WHERE account_id = ? AND jid = ?",
                    (acc.id, c.jid),
                )
            if new_ver is not None:
                conn.execute(
                    "INSERT INTO kv (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (ver_key, new_ver),
                )
            return inserted_rows

        inserted_rows = await self.core.db.run(job)
        added_items: list[ContactItem] = []
        changed_items: list[ContactItem] = []
        for jid, sub, clean_sub, ask, groups, rname in parsed:
            c = self.contacts.get(acc.id, jid)
            if c is None:
                continue
            if sub == "remove":
                c.update(in_roster=False, subscription="none", ask="")
            else:
                c.update(in_roster=True, subscription=clean_sub, ask=ask, roster_name=rname)
                c.set_groups(groups)
                c.is_gateway = "@" not in jid
            c.refresh_name()
            changed_items.append(c)
        for row, groups in inserted_rows:
            if self.contacts.get(acc.id, row["jid"]) is not None:
                continue
            c = self.contacts._from_row(row)
            c.set_groups(groups)
            c.refresh_name()
            self.contacts.by_key[(acc.id, c.jid)] = c
            added_items.append(c)
        if added_items:
            self.contacts.store.splice(self.contacts.store.get_n_items(), 0, added_items)
            for c in added_items:
                self.contacts.emit("added", c)
        for c in stale_contacts:
            c.update(in_roster=False, subscription="none", ask="")
            c.refresh_name()
            changed_items.append(c)
        for c in changed_items:
            self.contacts.emit("changed", c)

    async def _apply_item(self, account_id: int, item: ET.Element) -> ContactItem | None:
        jid = util.bare(item.get("jid", ""))
        if not jid:
            return None
        sub = item.get("subscription", "none")
        c = await self.contacts.ensure(account_id, jid, in_roster=sub != "remove")
        if sub == "remove":
            c.update(in_roster=False, subscription="none", ask="")
        else:
            c.update(in_roster=True, subscription=sub if sub in ("none", "to", "from", "both") else "none",
                     ask=item.get("ask", ""), roster_name=item.get("name", ""))
            c.set_groups([g.text or "" for g in item.findall("{%s}group" % NS_ROSTER) if g.text])
            c.is_gateway = "@" not in jid
        await self.contacts.save(c)
        return c

    def _on_roster_push(self, session, iq) -> None:
        frm = iq["from"].bare if iq["from"] else ""
        if frm and frm != session.jid:
            session.reply_iq(iq, error="service-unavailable")   # spoofed roster push
            return
        query = iq.xml.find("{%s}query" % NS_ROSTER)
        session.reply_iq(iq)
        if query is None:
            return

        async def apply():
            for item in query.findall("{%s}item" % NS_ROSTER):
                await self._apply_item(session.account.id, item)
            if query.get("ver") is not None:
                await self.core.db.kv_set("roster_ver:%d" % session.account.id, query.get("ver", ""))
        aio.spawn(apply())

    async def _roster_set(self, session, jid: str, name: str | None = None, groups: list[str] | None = None,
                          remove: bool = False) -> None:
        q = ET.Element("{%s}query" % NS_ROSTER)
        item = ET.SubElement(q, "{%s}item" % NS_ROSTER, {"jid": jid})
        if remove:
            item.set("subscription", "remove")
        else:
            if name:
                item.set("name", name)
            for g in groups or []:
                ET.SubElement(item, "{%s}group" % NS_ROSTER).text = g
        await session.iq("set", None, q)

    async def add_contact(self, session, jid: str, name: str = "", groups: list[str] | None = None,
                          message: str = "") -> ContactItem:
        jid = util.bare(jid)
        await self._roster_set(session, jid, name, groups)
        nick = session.account.nickname
        extra = []
        if nick:
            n = ET.Element("{%s}nick" % NS_NICK)
            n.text = nick
            extra.append(n)
        session.send_presence(to=jid, ptype="subscribe", status=message, extra=extra)
        # pre-approve their request for our presence, so it is mutual in one step (RFC 6121 3.4)
        if "presence_preapproval" in getattr(session.xmpp, "features", set()) or True:
            session.send_presence(to=jid, ptype="subscribed")
        c = await self.contacts.ensure(session.account.id, jid, in_roster=True)
        if name and not c.roster_name:
            c.roster_name = name
            await self.contacts.save(c)
        return c

    async def remove_contact(self, session, jid: str) -> None:
        await self._roster_set(session, util.bare(jid), remove=True)

    async def rename(self, session, c: ContactItem, name: str) -> None:
        await self._roster_set(session, c.jid, name, c.groups)

    async def set_groups(self, session, c: ContactItem, groups: list[str]) -> None:
        await self._roster_set(session, c.jid, c.roster_name, groups)

    async def set_local_nickname(self, c: ContactItem, nickname: str) -> None:
        c.nickname = nickname
        await self.contacts.save(c)

    def accept(self, session, jid: str) -> None:
        """Let them see our status, and ask to see theirs if we don't yet."""
        jid = util.bare(jid)
        session.send_presence(to=jid, ptype="subscribed")
        c = self.contacts.get(session.account.id, jid)
        if c is None or not c.we_see:
            session.send_presence(to=jid, ptype="subscribe")

    def decline(self, session, jid: str) -> None:
        session.send_presence(to=util.bare(jid), ptype="unsubscribed")

    def set_sharing(self, session, jid: str, share_mine: bool | None = None, see_theirs: bool | None = None) -> None:
        jid = util.bare(jid)
        if share_mine is not None:
            session.send_presence(to=jid, ptype="subscribed" if share_mine else "unsubscribed")
        if see_theirs is not None:
            session.send_presence(to=jid, ptype="subscribe" if see_theirs else "unsubscribe")

    # ================================================================== presence
    def _on_presence(self, session, el: ET.Element) -> None:
        frm = el.get("from", "")
        if not frm:
            return
        # Group chat presence belongs to the group service
        if el.find("{%s}x" % NS_MUC_USER) is not None or self.core.muc.is_room(session.account.id, util.bare(frm)):
            self.core.muc.on_presence(session, el)
            return
        ptype = el.get("type", "")
        bare, res = util.bare(frm), util.resource(frm)
        acc = session.account
        if bare == acc.jid:
            if ptype in ("", "unavailable"):
                self._own_device_presence(session, res, el, ptype)
            return
        if ptype in ("subscribe", "subscribed", "unsubscribe", "unsubscribed"):
            aio.spawn(self._on_subscription(session, bare, ptype, el))
            return
        if ptype == "error":
            return
        c = self.contacts.get(acc.id, bare)
        if c is None:
            if ptype == "":
                aio.spawn(self._presence_unknown(session, bare, res, el))
            return
        self._apply_presence(session, c, res, ptype, el)

    async def _presence_unknown(self, session, bare, res, el) -> None:
        c = await self.contacts.ensure(session.account.id, bare)
        self._apply_presence(session, c, res, "", el)

    def _apply_presence(self, session, c: ContactItem, res: str, ptype: str, el: ET.Element) -> None:
        if ptype == "unavailable":
            c.resources.pop(res, None)
            if not c.resources:
                c.last_seen = now_ms()
        else:
            show = (el.findtext("{%s}show" % NS_CLIENT) or "available").strip() or "available"
            if show not in ("away", "chat", "dnd", "xa"):
                show = "available"
            try:
                prio = int(el.findtext("{%s}priority" % NS_CLIENT) or 0)
            except ValueError:
                prio = 0
            info = {"show": show, "status": el.findtext("{%s}status" % NS_CLIENT) or "", "priority": prio}
            caps = el.find("{%s}c" % NS_CAPS)
            if caps is not None:
                info["caps"] = "%s#%s" % (caps.get("node", ""), caps.get("ver", ""))
            idle = el.find("{%s}idle" % NS_IDLE)
            info["idle"] = parse_stamp(idle.get("since")) if idle is not None else None
            c.resources[res] = info
            upd = el.find("{%s}x/{%s}photo" % (NS_VCARD_UPDATE, NS_VCARD_UPDATE))
            if upd is not None and upd.text:
                h = upd.text.strip()
                if h != c.avatar_hash and self._bad_vcard_hashes.get((session.account.id, c.jid)) != h:
                    aio.spawn(self.fetch_vcard_avatar(session, c, h))
        show, status = c.best_presence()
        idles = [float(r["idle"]) for r in c.resources.values() if r.get("idle")]
        c.update(show=show, status=status, idle_since=int(min(idles) * 1000) if idles else 0)
        self.core.on_contact_presence(session.account, c)

    def _own_device_presence(self, session, res: str, el: ET.Element, ptype: str) -> None:
        devices = self.core.own_devices.setdefault(session.account.id, {})
        if ptype == "unavailable":
            devices.pop(res, None)
        elif res != util.resource(session.bound_jid):
            devices[res] = {"show": el.findtext("{%s}show" % NS_CLIENT) or "available"}

    async def _on_subscription(self, session, bare: str, ptype: str, el: ET.Element) -> None:
        acc = session.account
        c = await self.contacts.ensure(acc.id, bare)
        nick = el.findtext("{%s}nick" % NS_NICK)
        if nick and not c.pep_nick:
            c.pep_nick = nick
            await self.contacts.save(c)
        if ptype == "subscribe":
            if c.blocked:
                return
            if c.sees_us:
                session.send_presence(to=bare, ptype="subscribed")   # already approved: re-confirm
                return
            if c.ask == "subscribe" or c.we_see:
                # we asked them first (or already see them): mutual sharing is what the user wanted
                session.send_presence(to=bare, ptype="subscribed")
                return
            policy = self.core.settings["privacy.strangers"]
            if policy == "block" and not c.in_roster:
                session.send_presence(to=bare, ptype="unsubscribed")
                return
            await self.core.requests.add_request(acc, bare, el.findtext("{%s}status" % NS_CLIENT) or "")
            self.emit("subscription", acc, bare, ptype)
            await self._check_request_encryption(session, acc, bare)
        else:
            self.emit("subscription", acc, bare, ptype)

    @staticmethod
    def _omemo_peer_protocol(omemo, account_id: int, bare: str) -> str:
        if omemo is None or not getattr(omemo, "available", False):
            return ""
        fn = getattr(omemo, "peer_protocol", None)
        if callable(fn):
            return fn(account_id, bare)
        has_fn = getattr(omemo, "has_peer_devices", None)
        if callable(has_fn) and has_fn(account_id, bare):
            return "omemo"
        devs = getattr(omemo, "_devices", None)
        if isinstance(devs, dict) and devs.get((account_id, bare)):
            return "omemo"
        return ""

    async def _check_request_encryption(self, session, acc, bare: str) -> None:
        pq = getattr(self.core, "pq", None)
        if pq is not None and pq.available and pq.has_peer_devices(acc.id, bare):
            return
        omemo = getattr(self.core, "omemo", None)
        proto = self._omemo_peer_protocol(omemo, acc.id, bare)
        if proto in ("omemo", "omemo2"):
            if self.core.requests.find(acc.id, bare) is not None:
                await self.core.requests.add_request(acc, bare, encryption=proto)
            self.core.notify_pre_quantum(acc.id, bare, proto)
            return
        if session is not None and getattr(session, "online", False):
            task = aio.spawn(self._probe_request_encryption(session, acc, bare))
            if hasattr(self.core, "_track"):
                self.core._track(task)

    async def _probe_request_encryption(self, session, acc, bare: str) -> None:
        pq = getattr(self.core, "pq", None)
        if pq is not None and pq.available:
            with contextlib.suppress(Exception):
                await pq.refresh_devices(session, bare)
            if pq.has_peer_devices(acc.id, bare):
                return
        omemo = getattr(self.core, "omemo", None)
        if omemo is None or not getattr(omemo, "available", False):
            return
        with contextlib.suppress(Exception):
            await omemo.refresh(session, bare)
            await omemo.review(session, bare)
        proto = self._omemo_peer_protocol(omemo, acc.id, bare)
        if proto in ("omemo", "omemo2"):
            if self.core.requests.find(acc.id, bare) is not None:
                await self.core.requests.add_request(acc, bare, encryption=proto)
            self.core.notify_pre_quantum(acc.id, bare, proto)

    def send_initial_presence(self, session) -> None:
        acc = session.account
        show = acc.show if acc.show != "offline" else "available"
        session.send_presence(show=show, status=acc.status)

    # ================================================================== blocking
    async def fetch_blocklist(self, session) -> None:
        try:
            res = await session.iq("get", None, ET.Element("{%s}blocklist" % NS_BLOCKING))
        except Exception:
            self.blocklist_supported[session.account.id] = False
            return
        self.blocklist_supported[session.account.id] = True
        blocked = {util.bare(i.get("jid", "")) for i in res.iter("{%s}item" % NS_BLOCKING)}
        for c in self.contacts.for_account(session.account.id):
            if c.blocked != (c.jid in blocked):
                c.blocked = c.jid in blocked
                await self.contacts.save(c)
        for jid in blocked:
            c = await self.contacts.ensure(session.account.id, jid)
            if not c.blocked:
                c.blocked = True
                await self.contacts.save(c)

    async def block(self, session, jid: str, report_spam: bool = False, reason_text: str = "") -> None:
        b = ET.Element("{%s}block" % NS_BLOCKING)
        item = ET.SubElement(b, "{%s}item" % NS_BLOCKING, {"jid": util.bare(jid)})
        if report_spam:
            r = ET.SubElement(item, "{%s}report" % NS_REPORTING, {"reason": "urn:xmpp:reporting:spam"})
            if reason_text:
                ET.SubElement(r, "{%s}text" % NS_REPORTING).text = reason_text
        await session.iq("set", None, b)
        c = await self.contacts.ensure(session.account.id, jid)
        c.blocked = True
        await self.contacts.save(c)

    async def unblock(self, session, jid: str) -> None:
        u = ET.Element("{%s}unblock" % NS_BLOCKING)
        ET.SubElement(u, "{%s}item" % NS_BLOCKING, {"jid": util.bare(jid)})
        await session.iq("set", None, u)
        c = await self.contacts.ensure(session.account.id, jid)
        c.blocked = False
        await self.contacts.save(c)

    def _on_block_push(self, session, iq) -> None:
        frm = iq["from"].bare if iq["from"] else ""
        if frm and frm != session.jid:
            session.reply_iq(iq, error="service-unavailable")
            return
        session.reply_iq(iq)
        el = iq.xml
        block = el.find("{%s}block" % NS_BLOCKING)
        unblock = el.find("{%s}unblock" % NS_BLOCKING)

        async def apply():
            if block is not None:
                for i in block.findall("{%s}item" % NS_BLOCKING):
                    c = await self.contacts.ensure(session.account.id, i.get("jid", ""))
                    c.blocked = True
                    await self.contacts.save(c)
            if unblock is not None:
                items = unblock.findall("{%s}item" % NS_BLOCKING)
                targets = [self.contacts.get(session.account.id, i.get("jid", "")) for i in items] if items else \
                    [c for c in self.contacts.for_account(session.account.id) if c.blocked]
                for t in targets:
                    if t is not None:
                        t.blocked = False
                        await self.contacts.save(t)
        aio.spawn(apply())

    # ================================================================== nick and avatars
    async def _on_nick(self, session, frm: str, items, retracted) -> None:
        nick = ""
        for it in items:
            nick = it.findtext("{%s}nick" % NS_NICK) or ""
        if frm == session.jid:
            if nick and not session.account.nickname:
                session.account.nickname = nick
            return
        c = self.contacts.get(session.account.id, frm)
        if c is not None and c.pep_nick != nick:
            c.pep_nick = nick
            await self.contacts.save(c)

    async def _on_avatar_meta(self, session, frm: str, items, retracted) -> None:
        for it in items:
            info = it.find("{%s}metadata/{%s}info" % (NS_AVATAR_META, NS_AVATAR_META))
            sha1 = info.get("id", "") if info is not None else ""
            await self._set_avatar_hash(session, frm, sha1, from_pep=True)

    async def _set_avatar_hash(self, session, jid: str, sha1: str, from_pep: bool) -> None:
        acc = session.account
        own = jid == acc.jid
        target = None if own else self.contacts.get(acc.id, jid)
        if not own and target is None:
            return
        assert own or target is not None
        if sha1:
            sha1 = _valid_sha1(sha1)
            if not sha1:
                return
        else:
            if target is None:
                acc.avatar = ""
            else:
                target.update(avatar="", avatar_hash="")
                await self.contacts.save(target)
            return
        p = avatar_path(sha1)
        exists = await aio.run_in_thread(os.path.exists, p)
        if not exists and from_pep:
            try:
                got = await Pep.get_items(session, None if own else jid, NS_AVATAR_DATA, [sha1])
                data_el = got[0].find("{%s}data" % NS_AVATAR_DATA) if got else None
                if data_el is not None and data_el.text:
                    raw_b64 = data_el.text.strip()

                    def save_pep_avatar():
                        data = base64.b64decode(raw_b64)
                        if hashlib.sha1(data).hexdigest() == sha1:
                            save_avatar(data)
                            return True
                        return False

                    exists = await aio.run_in_thread(save_pep_avatar)
            except Exception as e:
                log.debug("avatar of %s: %s", jid, e)
        if exists:
            if target is None:
                acc.avatar = p
            else:
                target.update(avatar=p, avatar_hash=sha1)
                await self.contacts.save(target)

    async def fetch_vcard_avatar(self, session, c: ContactItem, sha1: str) -> None:
        key = (c.account_id, c.jid)
        if key in self._vcard_fetching:
            return
        raw_sha1 = (sha1 or "").strip()
        sha1 = _valid_sha1(raw_sha1)
        if not sha1:
            self._bad_vcard_hashes[key] = raw_sha1
            return
        p = avatar_path(sha1)
        if p and await aio.run_in_thread(os.path.exists, p):
            c.update(avatar=p, avatar_hash=sha1)
            await self.contacts.save(c)
            return
        self._vcard_fetching.add(key)
        try:
            res = await session.iq("get", c.jid, ET.Element("{%s}vCard" % NS_VCARD))
            binval = res.findtext(".//{%s}PHOTO/{%s}BINVAL" % (NS_VCARD, NS_VCARD))
            if binval:
                got, saved = await aio.run_in_thread(lambda: save_avatar(base64.b64decode("".join(binval.split()))))
                self._bad_vcard_hashes.pop(key, None)
                c.update(avatar=saved, avatar_hash=got)
                await self.contacts.save(c)
            else:
                self._bad_vcard_hashes[key] = raw_sha1
        except Exception as e:
            log.debug("vCard avatar of %s: %s", c.jid, e)
        finally:
            self._vcard_fetching.discard(key)

    async def fetch_own_profile(self, session) -> None:
        with contextlib.suppress(Exception):
            items = await Pep.get_items(session, None, NS_AVATAR_META, max_items=1)
            for it in items:
                info = it.find("{%s}metadata/{%s}info" % (NS_AVATAR_META, NS_AVATAR_META))
                if info is not None:
                    await self._set_avatar_hash(session, session.jid, info.get("id", ""), True)
        with contextlib.suppress(Exception):
            items = await Pep.get_items(session, None, NS_NICK, max_items=1)
            for it in items:
                nick = it.findtext("{%s}nick" % NS_NICK)
                if nick and not session.account.nickname:
                    session.account.nickname = nick

    async def publish_avatar(self, session, data: bytes, mime: str, width: int, height: int) -> None:
        def prep():
            sha1, p = save_avatar(data)
            b64 = base64.b64encode(data).decode()
            return sha1, p, b64

        sha1, p, b64 = await aio.run_in_thread(prep)
        d = ET.Element("{%s}data" % NS_AVATAR_DATA)
        d.text = b64
        opts = {"pubsub#access_model": "open"}
        await Pep.publish(session, NS_AVATAR_DATA, d, sha1, opts)
        meta = ET.Element("{%s}metadata" % NS_AVATAR_META)
        ET.SubElement(meta, "{%s}info" % NS_AVATAR_META, {"id": sha1, "type": mime, "bytes": str(len(data)),
                                                           "width": str(width), "height": str(height)})
        await Pep.publish(session, NS_AVATAR_META, meta, sha1, opts)
        session.account.avatar = p

    async def publish_nick(self, session, nick: str) -> None:
        n = ET.Element("{%s}nick" % NS_NICK)
        n.text = nick
        await Pep.publish(session, NS_NICK, n, "current", {"pubsub#access_model": "presence"})
