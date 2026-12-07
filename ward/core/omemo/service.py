"""OMEMO for Ward, written directly on python-omemo (no slixmpp-omemo).

OMEMO 2 (urn:xmpp:omemo:2) encrypts the whole message with Stanza Content Encryption; legacy OMEMO 0.3 (oldmemo,
optional, AGPL-3.0) encrypts only the body, for today's Conversations, Gajim and Dino.  Each recipient device gets
the best version it supports.

Trust: blind trust before verification (the default) trusts new devices automatically until one of the contact's
devices has been verified; after that, and in manual mode, new devices wait for a decision.  Devices waiting for a
decision are simply left out when encrypting (python-omemo would otherwise refuse to send at all): during
encryption only, an undecided device counts as distrusted.  That is done with a context variable, so it never
affects decryption running at the same time, which shows such messages with a "new device" warning."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import copy
import json
import logging
import os
import time
from typing import Any
from xml.etree import ElementTree as ET

from gi.repository import GObject

from ... import aio, deps, util
from ...i18n import _
from .. import stanzas
from ..chat import EncryptionBlocked, Incoming, OnlyThisDevice
from ..models import DeviceItem
from ..pep import Pep
from . import sce, trust
from .storage import WardStorage

log = logging.getLogger("ward.omemo")

import omemo
import twomemo
from omemo.session_manager import (
    MessageNotForUs,
    NoEligibleDevices,
    SenderDistrusted,
    SenderNotFound,
    SessionManager,
    StillUndecided,
    TrustDecisionFailed,
)
from omemo.types import TrustLevel

try:
    import oldmemo
    HAVE_OLDMEMO = deps.legacy_omemo_available()
except Exception as _e:  # optional: OMEMO 2 only (missing, or broken by an incompatible dependency)
    logging.getLogger("ward.omemo").info("legacy OMEMO unavailable: %s", _e)
    oldmemo = None  # type: ignore[assignment]
    HAVE_OLDMEMO = False


def _load_etree() -> None:
    """twomemo.etree compiles three XML schemas with xmlschema on import (about 100 ms).  Do that in the worker
    pool when the first OMEMO manager starts, not on the main thread while the window is opening."""
    import twomemo.etree  # noqa: F401


NS2 = twomemo.twomemo.NAMESPACE
NS1 = oldmemo.oldmemo.NAMESPACE if HAVE_OLDMEMO else "eu.siacs.conversations.axolotl"
DEVICES2 = "urn:xmpp:omemo:2:devices"
BUNDLES2 = "urn:xmpp:omemo:2:bundles"
DEVICES1 = "eu.siacs.conversations.axolotl.devicelist"
FALLBACK = "This message is encrypted with OMEMO. Your app does not support it, or this device was not added."
OPEN = {"pubsub#access_model": "open", "pubsub#persist_items": "true"}
SELF_HEAL_COOLDOWN_S = 300.0

_encrypting: contextvars.ContextVar[bool] = contextvars.ContextVar("ward_omemo_encrypting", default=False)


def _manager_class(service: OmemoService, session):
    """A SessionManager whose XMPP hooks talk through this account's session."""

    class Manager(SessionManager):
        @staticmethod
        async def _upload_bundle(bundle) -> None:
            if bundle.namespace == NS2:
                item = twomemo.etree.serialize_bundle(bundle)
                await Pep.publish(session, BUNDLES2, item, str(bundle.device_id), {**OPEN, "pubsub#max_items": "max"})
            else:
                item = oldmemo.etree.serialize_bundle(bundle)
                await Pep.publish(session, "eu.siacs.conversations.axolotl.bundles:%d" % bundle.device_id, item,
                                  "current", {**OPEN, "pubsub#max_items": "1"})

        @staticmethod
        async def _download_bundle(namespace: str, bare_jid: str, device_id: int):
            try:
                if namespace == NS2:
                    items = await Pep.get_items(session, bare_jid, BUNDLES2, [str(device_id)])
                else:
                    items = await Pep.get_items(session, bare_jid, "eu.siacs.conversations.axolotl.bundles:%d"
                                                % device_id, max_items=1)
            except Exception as e:
                if getattr(e, "condition", "") == "item-not-found":
                    raise omemo.BundleNotFound(str(e)) from e
                raise omemo.BundleDownloadFailed(str(e)) from e
            if not items or len(items[0]) == 0:
                raise omemo.BundleNotFound("no bundle for %s/%d" % (bare_jid, device_id))
            el = items[0][0]
            try:
                if namespace == NS2:
                    return twomemo.etree.parse_bundle(el, bare_jid, device_id)
                return oldmemo.etree.parse_bundle(el, bare_jid, device_id)
            except Exception as e:
                raise omemo.BundleDownloadFailed("bad bundle: %s" % e) from e

        @staticmethod
        async def _delete_bundle(namespace: str, device_id: int) -> None:
            with contextlib.suppress(Exception):
                if namespace == NS2:
                    await Pep.retract(session, BUNDLES2, str(device_id), notify=False)
                else:
                    await Pep.delete_node(session, "eu.siacs.conversations.axolotl.bundles:%d" % device_id)

        @staticmethod
        async def _upload_device_list(namespace: str, device_list) -> None:
            if namespace == NS2:
                item, node = twomemo.etree.serialize_device_list(device_list), DEVICES2
            else:
                item, node = oldmemo.etree.serialize_device_list(device_list), DEVICES1
            try:
                await Pep.publish(session, node, item, "current", {**OPEN, "pubsub#max_items": "1"})
            except Exception as e:
                raise omemo.DeviceListUploadFailed(str(e)) from e

        @staticmethod
        async def _download_device_list(namespace: str, bare_jid: str):
            node = DEVICES2 if namespace == NS2 else DEVICES1
            try:
                items = await Pep.get_items(session, bare_jid, node, max_items=1)
            except Exception as e:
                if getattr(e, "condition", "") in ("item-not-found", "service-unavailable", "feature-not-implemented"):
                    return {}
                raise omemo.DeviceListDownloadFailed(str(e)) from e
            if not items or len(items[0]) == 0:
                return {}
            try:
                if namespace == NS2:
                    return twomemo.etree.parse_device_list(items[0][0])
                return oldmemo.etree.parse_device_list(items[0][0])
            except Exception as e:
                log.info("malformed device list of %s: %s", bare_jid, e)
                return {}

        async def _evaluate_custom_trust_level(self, device) -> TrustLevel:
            name = device.trust_level_name
            if not trust.fingerprint(device.identity_key):
                # a device with an unusable identity key: never encrypt to it, but still show its messages
                return TrustLevel.DISTRUSTED if _encrypting.get() else TrustLevel.UNDECIDED
            if name in trust.ENCRYPT_TO:
                return TrustLevel.TRUSTED
            if name == trust.DISTRUSTED:
                return TrustLevel.DISTRUSTED
            # UNDECIDED (or anything unknown): left out while encrypting, readable when decrypting
            return TrustLevel.DISTRUSTED if _encrypting.get() else TrustLevel.UNDECIDED

        async def _make_trust_decision(self, undecided, identifier) -> None:
            raise TrustDecisionFailed("undecided devices are decided before encrypting")

        @staticmethod
        async def _send_message(message, bare_jid: str) -> None:
            """Key exchange and session healing messages without content."""
            el = session.new_message(bare_jid, "chat", util.random_id(16))
            if message.namespace == NS2:
                el.append(twomemo.etree.serialize_message(message))
            else:
                el.append(oldmemo.etree.serialize_message(message))
            stanzas.add_hint(el, "store")
            session.send(el)

    return Manager


class OmemoService(GObject.Object):
    __gsignals__ = {
        # (chat or None, jid, [DeviceItem]) new devices the user should know about
        "new-devices": (GObject.SignalFlags.RUN_LAST, None, (object, str, object)),
        "devices-changed": (GObject.SignalFlags.RUN_LAST, None, (int, str)),   # account id, jid
        "ready": (GObject.SignalFlags.RUN_LAST, None, (int,)),
    }

    def __init__(self, core):
        super().__init__()
        if not deps.omemo_available():
            raise ImportError("python-omemo is not installed")
        self.core = core
        self.available = True
        self.managers: dict[int, SessionManager] = {}
        self._creating: dict[int, asyncio.Task] = {}
        self._refreshed: dict[int, set[tuple[str, str]]] = {}   # account -> {(jid, namespace)}
        self._namespaces: dict[int, list[str]] = {}
        self._devices: dict[tuple[int, str], frozenset] = {}
        self._reviewing: dict[tuple[int, str], asyncio.Task] = {}
        self._reflections: dict[str, list[ET.Element]] = {}
        self._history_syncing: set[int] = set()
        self._heal_cooldowns: dict[tuple[int, str, int], float] = {}
        core.pep.register(DEVICES2, lambda s, f, i, r: self._on_device_list(s, f, i, NS2))
        if HAVE_OLDMEMO:
            core.pep.register(DEVICES1, lambda s, f, i, r: self._on_device_list(s, f, i, NS1))

    def _record_error(self, op: str, target: str, detail: str, account_id: int = 0) -> None:
        e2e = getattr(self.core, "e2e", None)
        if e2e is not None and hasattr(e2e, "record_error"):
            ctx = "%s %s" % (op, target) if target else op
            e2e.record_error("omemo", ctx, detail, account_id=account_id)

    @property
    def legacy_enabled(self) -> bool:
        return HAVE_OLDMEMO and bool(self.core.settings["encryption.legacy_omemo"])

    @property
    def legacy_installed(self) -> bool:
        return HAVE_OLDMEMO

    def btbv(self, account_id: int) -> bool:
        return self.core.settings["encryption.trust"] == "btbv"

    # ================================================================== lifecycle
    def attach(self, session) -> None:
        session.add_feature(DEVICES2 + "+notify")
        if HAVE_OLDMEMO:
            session.add_feature(DEVICES1 + "+notify")
        session.connect("offline", lambda s: self._refreshed.pop(s.account.id, None))

    def ready(self, session) -> bool:
        return session.account.id in self.managers

    def has_peer_devices(self, account_id: int, jid: str) -> bool:
        """Synchronous check: True if this contact has known OMEMO devices."""
        return bool(self._devices.get((account_id, util.bare(jid))))

    def peer_protocol(self, account_id: int, jid: str) -> str:
        """Return 'omemo2' or 'omemo' for known OMEMO devices of a peer, or '' if none."""
        devs = self._devices.get((account_id, util.bare(jid)))
        if not devs:
            return ""
        if any(NS2 in getattr(d, "namespaces", ()) for d in devs):
            return "omemo2"
        return "omemo"

    def drop_account(self, account_id: int) -> None:
        t = self._creating.pop(account_id, None)
        if t is not None:
            t.cancel()
        self.managers.pop(account_id, None)
        self._refreshed.pop(account_id, None)
        self._namespaces.pop(account_id, None)
        self._history_syncing.discard(account_id)
        for k in [k for k in self._heal_cooldowns if k[0] == account_id]:
            self._heal_cooldowns.pop(k, None)
        for k in [k for k in self._devices if k[0] == account_id]:
            self._devices.pop(k, None)
        for k in [k for k in self._reviewing if k[0] == account_id]:
            rt = self._reviewing.pop(k, None)
            if rt is not None:
                rt.cancel()

    def shutdown(self) -> None:
        for t in list(self._creating.values()):
            t.cancel()
        self._creating.clear()
        for t in list(self._reviewing.values()):
            t.cancel()
        self._reviewing.clear()
        self.managers.clear()
        self._refreshed.clear()
        self._namespaces.clear()
        self._devices.clear()
        self._reflections.clear()
        self._history_syncing.clear()
        self._heal_cooldowns.clear()

    async def on_online(self, session, resumed: bool) -> None:
        if resumed and self.ready(session):
            return
        try:
            await self.manager(session)
        except Exception as e:
            log.warning("OMEMO could not start for %s: %s", session.jid, e)

    async def manager(self, session) -> SessionManager:
        aid = session.account.id
        m = self.managers.get(aid)
        if m is not None:
            return m
        task = self._creating.get(aid)
        if task is None:
            task = aio.spawn(self._create(session))
            self._creating[aid] = task
        try:
            return await asyncio.shield(task)
        finally:
            if task.done():
                self._creating.pop(aid, None)

    async def _create(self, session) -> SessionManager:
        await aio.run_in_thread(_load_etree)
        acc = session.account
        storage = WardStorage(self.core.db, acc.id)
        await self._repair_device_lists(storage)
        # the internal option _omemo_backends (legacy | omemo2) lets the test-suite play an older client
        only = acc.options.get("_omemo_backends") or os.environ.get("WARD_OMEMO_BACKENDS", "")
        backends: list[Any] = [] if only == "legacy" else [twomemo.Twomemo(storage)]
        if HAVE_OLDMEMO and only != "omemo2":
            backends.append(oldmemo.Oldmemo(storage))
        cls = _manager_class(self, session)
        rotation = int(self.core.settings["advanced.spk_rotation_days"]) * 86400
        # Device labels are an OMEMO 2 feature; python-omemo cannot sign one while legacy OMEMO is loaded
        label_ok = not any(getattr(b, "namespace", "") == NS1 for b in backends)
        m = await cls.create(backends, storage, acc.jid, None, trust.UNDECIDED,
                             signed_pre_key_rotation_period=rotation,
                             pre_key_refill_threshold=int(self.core.settings["advanced.prekey_threshold"]))
        if label_ok:
            with contextlib.suppress(Exception):
                await m.set_own_label("Ward")
        with contextlib.suppress(Exception):
            await m.ensure_data_consistency()
        with contextlib.suppress(Exception):
            await m.after_history_sync()
        m._ward_storage = storage   # type: ignore[attr-defined]
        m._ward_backends = {b.namespace: b for b in backends}   # type: ignore[attr-defined]
        self._namespaces[acc.id] = [b.namespace for b in backends]
        self.managers[acc.id] = m
        acc.omemo_ready = True
        self.emit("ready", acc.id)
        for chat in self.core.chats.for_account(acc.id):
            self.core.e2e.refresh(chat)
        return m

    def history_sync(self, session, started: bool) -> None:
        if started:
            self._history_syncing.add(session.account.id)
        else:
            self._history_syncing.discard(session.account.id)
        m = self.managers.get(session.account.id)
        if m is None:
            return
        if started:
            with contextlib.suppress(Exception):
                m.before_history_sync()
        else:
            aio.spawn(m.after_history_sync())

    async def diagnostics(self, session) -> dict[str, Any]:
        """Collect OMEMO health metrics including a live PEP device list check."""
        info: dict[str, Any] = {
            "available": self.available,
            "ready": self.ready(session),
            "legacy_enabled": self.legacy_enabled,
            "device_id": None,
            "session_count": 0,
            "pep_checked": False,
            "pep_omemo2_listed": False,
            "pep_omemo2_count": 0,
            "pep_legacy_listed": False,
            "pep_legacy_count": 0,
            "pep_error": "",
        }
        acc = session.account
        m = self.managers.get(acc.id)
        if m is None and session.online:
            with contextlib.suppress(Exception):
                m = await self.manager(session)
        info["ready"] = m is not None
        if m is not None:
            with contextlib.suppress(Exception):
                own = (await m.get_own_device_information())[0]
                info["device_id"] = int(own.device_id)
        with contextlib.suppress(Exception):
            cnt = await self.core.db.scalar(
                "SELECT COUNT(*) FROM omemo_store WHERE account_id = ? AND key LIKE '%/double_ratchet'",
                (acc.id,),
            )
            info["session_count"] = int(cnt or 0)
        if session.online and m is not None and info["device_id"] is not None:
            info["pep_checked"] = True
            cls = type(m)
            try:
                lst2 = dict(await cls._download_device_list(NS2, session.jid))
                info["pep_omemo2_count"] = len(lst2)
                info["pep_omemo2_listed"] = info["device_id"] in lst2
            except Exception as e:
                info["pep_error"] = str(e)
            if self.legacy_enabled:
                try:
                    lst1 = dict(await cls._download_device_list(NS1, session.jid))
                    info["pep_legacy_count"] = len(lst1)
                    info["pep_legacy_listed"] = info["device_id"] in lst1
                except Exception as e:
                    if not info["pep_error"]:
                        info["pep_error"] = str(e)
        return info

    # ================================================================== devices and trust
    async def _on_device_list(self, session, frm: str, items, namespace: str) -> None:
        m = self.managers.get(session.account.id)
        if m is None or not items:
            return
        el = items[-1]
        child = el[0] if len(el) else None
        if child is None:
            return
        try:
            device_list = twomemo.etree.parse_device_list(child) if namespace == NS2 else \
                oldmemo.etree.parse_device_list(child)
        except Exception:
            return
        try:
            await m.update_device_list(namespace, frm, device_list)
        except Exception as e:
            log.info("device list update for %s failed: %s", frm, e)
            return
        self._refreshed.setdefault(session.account.id, set()).add((frm, namespace))
        await self.review(session, frm)

    async def refresh(self, session, jid: str, force: bool = False) -> None:
        """Make sure we have every device list of a JID, one per OMEMO version (PEP keeps contacts' lists current
        afterwards, but the two lists arrive separately)."""
        done = self._refreshed.setdefault(session.account.id, set())
        m = await self.manager(session)
        for ns in self._namespaces.get(session.account.id, [NS2]):
            if (jid, ns) in done and not force:
                continue
            try:
                await m.refresh_device_list(ns, jid)
            except Exception as e:
                log.debug("device list %s of %s: %s", ns, jid, e)
            done.add((jid, ns))

    async def review(self, session, jid: str) -> list:
        """Apply blind trust to new devices, remember first-seen dates, refresh chat banners."""
        key = (session.account.id, jid)
        existing = self._reviewing.get(key)
        if existing is not None and not existing.done():
            return await existing
        task = asyncio.ensure_future(self._do_review(session, jid))
        self._reviewing[key] = task
        try:
            return await task
        finally:
            if self._reviewing.get(key) is task:
                self._reviewing.pop(key, None)

    async def _do_review(self, session, jid: str) -> list:
        m = await self.manager(session)
        acc = session.account
        try:
            devices = await m.get_device_information(jid)
        except Exception as e:
            log.info("device information of %s: %s", jid, e)
            return []
        verified = any(d.trust_level_name == trust.VERIFIED for d in devices)
        undecided = []
        now = int(time.time() * 1000)
        own_id = (await m.get_own_device_information())[0].device_id
        if devices:
            await self.core.db.executemany(
                "INSERT OR IGNORE INTO omemo_devices (account_id, jid, device_id, first_seen) VALUES (?, ?, ?, ?)",
                [(acc.id, jid, d.device_id, now) for d in devices],
            )
        for d in devices:
            if d.trust_level_name != trust.UNDECIDED:
                continue
            if jid == acc.jid and d.device_id != own_id and self.btbv(acc.id):
                # Linked devices of the same account are trusted like the account itself; otherwise a verified
                # laptop would silently stop encrypting copies for a newly linked phone.
                await m.set_trust(jid, d.identity_key, trust.BLIND)
            elif self.btbv(acc.id) and not verified:
                await m.set_trust(jid, d.identity_key, trust.BLIND)
            elif not (jid == acc.jid and d.device_id == own_id):
                undecided.append(d)
        devices = await m.get_device_information(jid)
        self._devices[(acc.id, jid)] = devices
        self.emit("devices-changed", acc.id, jid)
        chat = self.core.chats.find(acc.id, jid, "chat")
        if chat is not None:
            chat.new_devices = len(undecided)
            self.core.e2e.refresh(chat)
        if undecided:
            self.emit("new-devices", chat, jid, [self._item(acc, d, None) for d in undecided])
        return list(devices)

    def _item(self, acc, d, own_id: int | None) -> DeviceItem:
        versions = []
        if NS2 in d.namespaces:
            versions.append("OMEMO 2")
        if NS1 in d.namespaces:
            versions.append(_("legacy"))
        fp = trust.fingerprint(d.identity_key)
        if not fp:
            versions.append(_("invalid key"))
        active = any(a for _ns, a in d.active)
        return DeviceItem(jid=d.bare_jid, device_id=d.device_id, fingerprint=fp,
                          label=d.label or "", trust=trust.UI.get(d.trust_level_name, "undecided"),
                          active=active, inactive=not active, own=d.bare_jid == acc.jid,
                          this_device=own_id is not None and d.device_id == own_id, versions=", ".join(versions))

    async def devices(self, session, jid: str) -> list[DeviceItem]:
        """Every device of a contact (or our own account), for the encryption page."""
        await self.refresh(session, jid)
        m = await self.manager(session)
        acc = session.account
        own_id = (await m.get_own_device_information())[0].device_id
        await self.review(session, jid)
        devices = await m.get_device_information(jid)
        meta = {r["device_id"]: r for r in await self.core.db.fetchall(
            "SELECT * FROM omemo_devices WHERE account_id = ? AND jid = ?", (acc.id, jid))}
        out = []
        inactive_days = int(self.core.settings["encryption.inactive_days"] or 0)
        for d in sorted(devices, key=lambda d: d.device_id):
            it = self._item(acc, d, own_id)
            r = meta.get(d.device_id)
            if r is not None:
                it.first_seen = r["first_seen"] or 0
                it.last_used = r["last_message"] or 0
            if inactive_days and it.last_used and time.time() * 1000 - it.last_used > inactive_days * 86400000:
                it.inactive = True
            out.append(it)
        return out

    async def own_fingerprint(self, session) -> tuple[int, str]:
        m = await self.manager(session)
        own = (await m.get_own_device_information())[0]
        return own.device_id, trust.fingerprint(own.identity_key)

    async def set_trust(self, session, jid: str, device_id: int, level: str) -> None:
        """level: VERIFIED | TRUSTED | DISTRUSTED | UNDECIDED"""
        m = await self.manager(session)
        for d in await m.get_device_information(jid):
            if d.device_id == device_id:
                await m.set_trust(jid, d.identity_key, level)
                if level == trust.VERIFIED:
                    await self.core.db.execute("UPDATE omemo_devices SET verified_at = ? WHERE account_id = ? AND "
                                               "jid = ? AND device_id = ?", (int(time.time() * 1000),
                                                                             session.account.id, jid, device_id))
        await self.review(session, jid)

    async def verify_uri(self, session, uri) -> tuple[int, int]:
        """Apply an xmpp:jid?omemo-sid-N=FP link: (devices verified, fingerprints that did not match)."""
        m = await self.manager(session)
        jid = util.bare(uri.jid)
        await self.refresh(session, jid, force=True)
        ok = bad = 0
        devices = {d.device_id: d for d in await m.get_device_information(jid)}
        for dev_id, fp in uri.omemo.items():
            d = devices.get(dev_id)
            if d is not None and trust.fingerprint(d.identity_key) == fp:
                await m.set_trust(jid, d.identity_key, trust.VERIFIED)
                ok += 1
            else:
                bad += 1
        await self.review(session, jid)
        return ok, bad

    async def verification_uri(self, session) -> str:
        """Our own link/QR content with every trusted device of ours, like Conversations shows."""
        from ..uri import build_xmpp

        m = await self.manager(session)
        own, others = await m.get_own_device_information()
        own_fp = trust.fingerprint(own.identity_key)
        fps = {own.device_id: own_fp} if own_fp else {}
        for d in others:
            if d.trust_level_name in (trust.VERIFIED,):
                fp = trust.fingerprint(d.identity_key)
                if fp:
                    fps[d.device_id] = fp
        if not fps:
            raise ValueError(_("This device has no usable identity key"))
        return build_xmpp(session.jid, omemo=fps)

    async def set_label(self, session, label: str) -> None:
        m = await self.manager(session)
        try:
            await m.set_own_label(label or None)
        except NotImplementedError:
            raise ValueError(_("Device names need OMEMO 2 (turn off legacy OMEMO)")) from None

    async def remove_own_device(self, session, device_id: int) -> None:
        """Take one of our other devices out of our published device lists, and delete its bundles so
        nobody can start a new session with it."""
        m = await self.manager(session)
        own = (await m.get_own_device_information())[0]
        if device_id == own.device_id:
            raise ValueError("cannot remove this device")
        cls = type(m)
        for ns in [NS2] + ([NS1] if HAVE_OLDMEMO else []):
            try:
                lst = dict(await cls._download_device_list(ns, session.jid))
            except Exception as e:
                log.info("device list %s of %s: %s", ns, session.jid, e)
                continue
            if device_id in lst:
                del lst[device_id]
                await cls._upload_device_list(ns, lst)
            # Always take the downloaded list as the truth, so a device that is already gone online stops being
            # shown from the local cache too.
            with contextlib.suppress(Exception):
                await m.update_device_list(ns, session.jid, lst)
        # The device list alone is not enough: a client that reads bundle items as devices (Ward Android
        # does) would keep encrypting for this device as long as its bundle is published.  Update the list
        # first; if the upload failed above, this is not reached and the bundle stays with the still-listed
        # device.  Errors here are ignored: item-not-found only means the bundle is already gone.
        with contextlib.suppress(Exception):
            await Pep.retract(session, BUNDLES2, str(device_id))
        if HAVE_OLDMEMO:
            with contextlib.suppress(Exception):
                await Pep.delete_node(session, "eu.siacs.conversations.axolotl.bundles:%d" % device_id)
        await self.review(session, session.jid)

    async def prune_orphan_bundles(self, session) -> int:
        """Delete OMEMO 2 bundle items of our own devices that are no longer in our device list."""
        m = await self.manager(session)
        listed = set(dict(await type(m)._download_device_list(NS2, session.jid)))
        if not listed:
            return 0                     # never prune against an empty or unreadable list
        items = await Pep.get_items(session, session.jid, BUNDLES2)
        n = 0
        for item in items:
            iid = item.get("id", "")
            if iid.isdigit() and int(iid) not in listed:
                with contextlib.suppress(Exception):
                    await Pep.retract(session, BUNDLES2, iid)
                    n += 1
        return n

    @staticmethod
    async def _repair_device_lists(storage: WardStorage) -> None:
        """Ensure every device ID in /devices/<jid>/list and /<ns>/<jid>/device_ids has its backing rows;
        otherwise python-omemo raises Maybe.fromJust: Nothing on startup.
        Note: storage.dump() returns raw JSON-encoded strings."""
        dump = await storage.dump()
        changed = False
        for k, raw in list(dump.items()):
            if not (k.startswith("/devices/") and k.endswith("/list")) and not k.endswith("/device_ids"):
                continue
            try:
                v = json.loads(raw) if isinstance(raw, str) else raw
            except Exception:
                continue
            if not isinstance(v, list):
                continue
            if k.startswith("/devices/") and k.endswith("/list"):
                prefix = k[:-len("/list")]
                cleaned = [did for did in v if f"{prefix}/{did}/active" in dump]
            else:
                prefix = k[:-len("/device_ids")]
                cleaned = [did for did in v if f"{prefix}/{did}/double_ratchet" in dump]
            if len(cleaned) != len(v):
                dump[k] = json.dumps(cleaned)
                changed = True
        if changed:
            await storage.replace_all(dump)

    async def remove_inactive_own_devices(self, session) -> int:
        """Compare local OMEMO keys against the live server device lists, remove inactive devices
        (server bundles + stale local device/session rows), prune orphan bundles, and ensure this
        device is published."""
        m = await self.manager(session)
        acc = session.account
        # 1. Fetch live server lists first so we never clean against a stale cache.
        with contextlib.suppress(Exception):
            await self.refresh(session, session.jid, force=True)
        with contextlib.suppress(Exception):
            await self.review(session, session.jid)
        # 2. Remove any inactive own devices from lists & PEP bundles.
        n = 0
        inactive_ids: set[int] = set()
        for d in await self.devices(session, session.jid):
            if d.inactive and not d.this_device:
                did = int(d.device_id)
                inactive_ids.add(did)
                with contextlib.suppress(Exception):
                    await self.remove_own_device(session, did)
                    n += 1
        # 3. Also purge stale local device/session rows in omemo_store for inactive own devices
        #    AND prune them from /devices/<jid>/list and /<ns>/<jid>/device_ids so python-omemo stays consistent.
        if inactive_ids:
            storage = WardStorage(self.core.db, acc.id)
            dump = await storage.dump()
            keep = {}
            changed = False
            list_key = f"/devices/{session.jid}/list"
            dev_id_suffix = f"/{session.jid}/device_ids"
            for k, raw in dump.items():
                if k == list_key or k.endswith(dev_id_suffix):
                    try:
                        v = json.loads(raw) if isinstance(raw, str) else raw
                    except Exception:
                        keep[k] = raw
                        continue
                    if isinstance(v, list):
                        cleaned = [did for did in v if did not in inactive_ids]
                        keep[k] = json.dumps(cleaned)
                        if len(cleaned) != len(v):
                            changed = True
                        continue
                drop = False
                if session.jid in k:
                    for did in inactive_ids:
                        if f"/{did}/" in k or k.endswith(f"/{did}"):
                            drop = True
                            break
                if drop:
                    changed = True
                else:
                    keep[k] = raw
            if changed:
                await storage.replace_all(keep)
                self._forget_account(acc.id)
                await self.manager(session)
        # 4. Prune orphaned OMEMO 2 bundles on the server and re-sync live state.
        with contextlib.suppress(Exception):
            n += await self.prune_orphan_bundles(session)
        with contextlib.suppress(Exception):
            await self.refresh(session, session.jid, force=True)
            await self.review(session, session.jid)
        return n

    async def forget_legacy(self, session) -> int:
        """Drop this account's legacy OMEMO (0.3) keys, sessions and published device, and stop publishing one.

        The legacy device is removed from the PEP device list and bundle, the legacy rows are deleted from the
        OMEMO storage (they can otherwise come back when the backend is loaded again), and the setting that
        loads legacy OMEMO is turned off so it does not create a new one.  Returns the number of stored rows
        that were removed."""
        acc = session.account
        storage = WardStorage(self.core.db, acc.id)
        before = await storage.dump()
        m = self.managers.pop(acc.id, None)
        if m is not None:
            with contextlib.suppress(Exception):
                await m.purge_backend(NS1)
            with contextlib.suppress(Exception):
                await m.shutdown()
        after = await storage.dump()
        prefix = "/%s" % NS1
        keep = {k: v for k, v in after.items() if k != prefix and not k.startswith(prefix + "/")}
        removed = sum(1 for k in before if k == prefix or k.startswith(prefix + "/"))
        await storage.replace_all(keep)
        self.core.settings.set("encryption.legacy_omemo", False)
        self._forget_account(acc.id)
        await self.manager(session)      # reloads without legacy, so no stale cache can bring its keys back
        # Belt and braces: purge_backend can leave the backend's own state behind if it failed halfway, and the
        # reload must not find any of it.
        await self.core.db.execute("DELETE FROM omemo_store WHERE account_id = ? AND (key = ? OR key LIKE ?)",
                                   (acc.id, prefix, prefix + "/%"))
        return removed

    async def forget_contact(self, session, jid: str) -> int:
        """Delete every local OMEMO record of a contact: devices, trust decisions and sessions.

        The contact's current device list is fetched again the next time they are used.  Returns the number of
        stored rows that were removed."""
        aid = session.account.id
        jid = util.bare(jid)
        m = self.managers.pop(aid, None)
        if m is not None:
            with contextlib.suppress(Exception):
                await m.shutdown()
        storage = WardStorage(self.core.db, aid)
        data = await storage.dump()
        inside = "/%s/" % jid
        keep = {k: v for k, v in data.items() if inside not in k and not k.endswith("/%s" % jid)}
        removed = len(data) - len(keep)
        await storage.replace_all(keep)
        await self.core.db.execute("DELETE FROM omemo_devices WHERE account_id = ? AND jid = ?", (aid, jid))
        self._forget_account(aid)
        await self.manager(session)
        return removed

    async def reset_identity(self, session) -> None:
        """Start over with a new identity (contacts will see a new device)."""
        m = self.managers.pop(session.account.id, None)
        old_id = None
        if m is not None:
            old_id = (await m.get_own_device_information())[0].device_id
            for ns in [NS2] + ([NS1] if HAVE_OLDMEMO else []):
                with contextlib.suppress(Exception):
                    await m.purge_backend(ns)
            with contextlib.suppress(Exception):
                await m.shutdown()
        await WardStorage(self.core.db, session.account.id).wipe()
        self._forget_account(session.account.id)
        m = await self.manager(session)
        if old_id is not None:
            with contextlib.suppress(Exception):
                await self.remove_own_device(session, old_id)

    # ------------------------------------------------------------------ backups
    async def export_trust(self, passphrase: str) -> bytes:
        entries = []
        for acc in self.core.accounts.list():
            m = self.managers.get(acc.id)
            if m is None:
                continue
            jids = {r["jid"] for r in await self.core.db.fetchall("SELECT DISTINCT jid FROM omemo_devices WHERE "
                                                                   "account_id = ?", (acc.id,))}
            for jid in jids:
                for d in await m.get_device_information(jid):
                    fp = trust.fingerprint(d.identity_key)
                    if fp:
                        entries.append(trust.TrustEntry(jid, fp, d.trust_level_name))
        return await aio.run_in_thread(trust.export_trust, entries, passphrase)

    async def import_trust(self, blob: bytes, passphrase: str) -> int:
        entries = await aio.run_in_thread(trust.import_trust, blob, passphrase)
        wanted = {(e.jid, e.fingerprint): e.level for e in entries}
        n = 0
        for acc in self.core.accounts.list():
            session = self.core.sessions.get(acc.id)
            m = self.managers.get(acc.id)
            if m is None or session is None:
                continue
            for jid in {e.jid for e in entries}:
                with contextlib.suppress(Exception):
                    await self.refresh(session, jid)
                    for d in await m.get_device_information(jid):
                        lvl = wanted.get((jid, trust.fingerprint(d.identity_key)))
                        if lvl and lvl != d.trust_level_name:
                            await m.set_trust(jid, d.identity_key, lvl)
                            n += 1
        return n

    async def export_device(self, session, passphrase: str) -> bytes:
        """Move this device to another computer: the identity and every session.  Use it on one machine only."""
        m = await self.manager(session)
        data = await m._ward_storage.dump()  # type: ignore[attr-defined]
        return await aio.run_in_thread(trust.seal, {"jid": session.jid, "store": data}, passphrase, "device")

    def _forget_account(self, account_id: int) -> None:
        self._refreshed.pop(account_id, None)
        self._devices = {k: v for k, v in self._devices.items() if k[0] != account_id}

    async def import_device(self, session, blob: bytes, passphrase: str) -> None:
        payload = await aio.run_in_thread(trust.unseal, blob, passphrase, "device")
        jid = payload.get("jid")
        if not isinstance(jid, str) or util.bare(jid) != session.jid:
            raise trust.BackupError(_("This file belongs to another account"))
        store = payload.get("store")
        if not isinstance(store, dict) or not store or not all(isinstance(k, str) and isinstance(v, str)
                                                               for k, v in store.items()):
            raise trust.BackupError(_("This file is damaged"))
        m = self.managers.pop(session.account.id, None)
        if m is not None:
            with contextlib.suppress(Exception):
                await m.shutdown()
        storage = WardStorage(self.core.db, session.account.id)
        previous = await storage.dump()
        await storage.replace_all(store)
        self._forget_account(session.account.id)
        try:
            await self.manager(session)
        except Exception:
            # A backup from an incompatible version must not cost the user the keys already on this device.
            await storage.replace_all(previous)
            self._forget_account(session.account.id)
            with contextlib.suppress(Exception):
                await self.manager(session)
            raise

    # ================================================================== chat header state
    def describe(self, chat) -> tuple[str, str]:
        acc = self.core.accounts.get(chat.account_id)
        if acc is None or acc.id not in self.managers:
            return "omemo", ""     # optimistic until OMEMO is up; sending will tell
        if chat.encryption == "omemo2":
            forced = "omemo2"
        elif chat.encryption in ("omemo", "omemo-legacy"):
            forced = "omemo-legacy"
        elif chat.encryption in ("", "default"):
            forced = "prefer-legacy" if self.core.settings.get("encryption.protocol", "omemo-legacy") == "omemo-legacy" else ""
        else:
            forced = ""
        if forced == "omemo-legacy" and not self.legacy_enabled:
            return "blocked", _("Legacy OMEMO is turned off in Preferences > Encryption")
        if chat.type == "groupchat":
            if forced == "omemo-legacy":
                return "omemo-legacy", _("Forced legacy OMEMO: only the text is encrypted, reactions and replies "
                                         "are not")
            if forced == "prefer-legacy" and self.legacy_enabled:
                return "omemo-legacy", _("Encrypted with OMEMO (legacy)")
            return "omemo", _("Forced OMEMO 2") if forced == "omemo2" else ""
        jid = chat.jid if chat.type == "chat" else ""
        devices = self._devices.get((acc.id, jid))
        if devices is None:
            return ("omemo-legacy" if (forced in ("omemo-legacy", "prefer-legacy") and self.legacy_enabled) else "omemo"), ""
        name = chat.name or chat.jid
        usable = [d for d in devices if d.trust_level_name in trust.ENCRYPT_TO and any(a for _n, a in d.active)]
        if not devices:
            return "blocked", _("%s has no encryption keys. They need an app with OMEMO, or you can turn "
                                "encryption off for this chat.") % name
        if not usable:
            return "blocked", _("None of %s's devices is trusted yet. Verify or trust a device to write.") % name
        if forced == "omemo2":
            supported = [d for d in usable if NS2 in d.namespaces]
            if not supported:
                return "blocked", _("None of %s's devices supports OMEMO 2") % name
            if len(supported) < len(usable):
                return "omemo", _("Some of %s's devices only support legacy OMEMO and will not get your "
                                  "messages") % name
            return "omemo", _("Forced OMEMO 2")
        if forced == "omemo-legacy":
            supported = [d for d in usable if NS1 in d.namespaces]
            if not supported:
                return "blocked", _("None of %s's devices supports legacy OMEMO") % name
            return "omemo-legacy", _("Forced legacy OMEMO: only the text is encrypted, reactions and replies "
                                     "are not")
        if forced == "prefer-legacy" and self.legacy_enabled:
            if any(NS1 in d.namespaces for d in usable):
                return "omemo-legacy", _("Encrypted end-to-end with OMEMO (legacy)")
            return "omemo", _("Encrypted end-to-end with OMEMO 2")
        legacy_only = [d for d in usable if NS2 not in d.namespaces]
        if legacy_only:
            if not self.legacy_enabled:
                if len(legacy_only) == len(usable):
                    return "blocked", _("%s only has devices with legacy OMEMO, which is turned off") % name
                return "omemo", _("Some devices use legacy OMEMO, which is turned off: they won't get your messages")
            return "omemo-legacy", _("Some devices use legacy OMEMO: only the text is encrypted, reactions and "
                                     "replies are not")
        return "omemo", ""

    # ================================================================== encrypting
    def _recipients(self, chat) -> set[str]:
        if chat.type == "groupchat":
            return self.core.muc.encryption_recipients(chat)
        if chat.type == "pm":
            return set()
        return {chat.jid}

    async def encrypt(self, session, chat, el: ET.Element, force: str = "") -> tuple[ET.Element, str]:
        m = await self.manager(session)
        acc = session.account
        if force == "omemo-legacy" and not self.legacy_enabled:
            raise EncryptionBlocked(_("Legacy OMEMO is turned off in Preferences > Encryption"))
        recipients = self._recipients(chat)
        if not recipients and chat.type != "groupchat":
            raise EncryptionBlocked(_("Private messages in groups cannot be encrypted"))
        # Our other devices must be able to decrypt the carbon copy of what we send.  The server reflects our own
        # messages to every resource of this account, so include our own bare JID in the OMEMO recipients.
        targets = set(recipients)
        if chat.type != "pm" and targets:
            targets.add(acc.jid)
        async def prepare_target(jid: str) -> None:
            await self.refresh(session, jid)
            if (acc.id, jid) not in self._devices:
                await self.review(session, jid)

        await asyncio.gather(*(prepare_target(jid) for jid in targets | {acc.jid}))
        inside, outside = stanzas.split_content(el)
        body = el.findtext("{%s}body" % stanzas.NS_CLIENT)
        to_jid = chat.jid
        # If none of the actual recipients advertise OMEMO 2 (e.g. Gajim / legacy OMEMO 0.3 clients),
        # encrypt the entire stanza (including carbons for our own devices) with legacy OMEMO rather
        # than emitting a split NS2+NS1 hybrid stanza.
        peer_recipients = {r for r in recipients if r != acc.jid}
        if force == "prefer-legacy":
            if self.legacy_enabled and body is not None:
                if not peer_recipients:
                    force = "omemo-legacy"
                else:
                    peer_has_ns1 = any(
                        NS1 in d.namespaces and any(a for _ns, a in d.active)
                        for jid in peer_recipients
                        for d in self._devices.get((acc.id, jid), ())
                    )
                    peer_has_ns2 = any(
                        NS2 in d.namespaces and any(a for _ns, a in d.active)
                        for jid in peer_recipients
                        for d in self._devices.get((acc.id, jid), ())
                    )
                    force = "omemo-legacy" if (peer_has_ns1 or not peer_has_ns2) else ""
            else:
                force = ""
        elif not force and self.legacy_enabled and body is not None and peer_recipients:
            peer_has_ns2 = any(
                NS2 in d.namespaces and any(a for _ns, a in d.active)
                for jid in peer_recipients
                for d in self._devices.get((acc.id, jid), ())
            )
            peer_has_ns1 = any(
                NS1 in d.namespaces and any(a for _ns, a in d.active)
                for jid in peer_recipients
                for d in self._devices.get((acc.id, jid), ())
            )
            peer_has_legacy_only = any(
                NS1 in d.namespaces and NS2 not in d.namespaces and any(a for _ns, a in d.active)
                for jid in peer_recipients
                for d in self._devices.get((acc.id, jid), ())
            )
            if peer_has_legacy_only or (not peer_has_ns2 and peer_has_ns1):
                force = "omemo-legacy"
        plaintexts: dict[str, bytes] = {}
        order: list[str] = []
        if force != "omemo-legacy":
            plaintexts[NS2] = sce.build([_copy(e) for e in inside], to_jid, acc.jid)
            order.append(NS2)
        if force != "omemo2" and self.legacy_enabled and body is not None:
            plaintexts[NS1] = body.encode("utf-8")
            order.append(NS1)
        if not plaintexts:
            if force == "omemo-legacy":
                if body is None:
                    # Reactions and other body-less updates cannot be carried by legacy OMEMO; send them the
                    # way Conversations does, without an OMEMO wrapper.
                    return el, ""
                raise EncryptionBlocked(_("Legacy OMEMO can only encrypt a text message"))
            raise EncryptionBlocked(_("Not sent: nothing could be encrypted"))
        token = _encrypting.set(True)
        try:
            messages, errors = await m.encrypt(frozenset(targets), plaintexts, backend_priority_order=order,
                                               identifier=str(chat.id))
        except NoEligibleDevices as e:
            if targets == {acc.jid}:
                raise OnlyThisDevice() from None
            if not recipients and chat.type == "groupchat":
                raise EncryptionBlocked(
                    _("No other members in this group have an encryption key yet. "
                      "They need to open the group first, or turn encryption off for this group.")) from None
            if body is None and self.legacy_enabled and force != "omemo2":
                return el, ""       # a reaction for legacy OMEMO users: see below
            names = ", ".join(sorted(getattr(e, "bare_jids", recipients) or recipients))
            if force == "omemo2":
                why = _("Not sent: %s has no OMEMO 2 device that can receive encrypted messages.") % names
            elif force == "omemo-legacy":
                why = _("Not sent: %s has no legacy OMEMO device that can receive encrypted messages.") % names
            else:
                why = _("Not sent: %s has no trusted device that can receive encrypted messages. "
                        "Check the contact's devices, or turn encryption off for this chat.") % names
            raise EncryptionBlocked(why) from None
        except StillUndecided:
            raise EncryptionBlocked(_("Not sent: decide about the new devices first")) from None
        except Exception as e:
            # a malformed bundle or identity key from the other side must not take the send path down with a
            # traceback: say what happened instead
            log.warning("OMEMO encryption failed: %s", e)
            self._record_error("encrypt", chat.jid, str(e), acc.id)
            raise EncryptionBlocked(_("OMEMO encryption failed: %s") % e) from None
        finally:
            _encrypting.reset(token)
        for err in errors:
            log.info("OMEMO encryption error (non-fatal): %s", err)
        out = ET.Element(el.tag, dict(el.attrib))
        namespaces = set()
        for msg in messages:
            if not msg.keys:
                continue        # python-omemo builds one message per backend, even when no device uses it
            if msg.namespace == NS2:
                out.append(twomemo.etree.serialize_message(msg))
            else:
                out.append(oldmemo.etree.serialize_message(msg))
            namespaces.add(msg.namespace)
        if not namespaces:
            if targets == {acc.jid}:
                raise OnlyThisDevice()
            if body is None and force != "omemo2" and self.legacy_enabled:
                # a reaction (or other body-less update) for people on legacy OMEMO, which can only encrypt a body:
                # it goes out unencrypted, as Conversations, Monal and Dino send them
                return el, ""
            if chat.type == "groupchat" and not recipients:
                raise EncryptionBlocked(_("Not sent: nobody else in this group can read encrypted messages yet. "
                                          "Invite people first, or turn encryption off for this group."))
            raise EncryptionBlocked(_("Not sent: nothing could be encrypted for the recipients"))
        for o in outside:
            if o.tag != "{%s}body" % stanzas.NS_CLIENT:
                out.append(o)
        if NS1 in namespaces and not self.core.settings["encryption.limit_legacy_extras"]:
            # legacy OMEMO only carries the body: everything else travels next to it, in the clear
            for child in inside:
                if child.tag not in ("{%s}body" % stanzas.NS_CLIENT,):
                    out.append(_copy(child))
        elif NS1 in namespaces:
            for child in inside:
                if child.tag in ("{%s}replace" % stanzas.NS_CORRECT, "{%s}fallback" % stanzas.NS_FALLBACK,
                                 "{%s}markable" % stanzas.NS_MARKERS):
                    out.append(_copy(child))
        stanzas.add_eme(out, NS2 if NS2 in namespaces else NS1, "OMEMO")
        stanzas.set_body(out, FALLBACK)
        if out.find("{%s}store" % stanzas.NS_HINTS) is None:
            stanzas.add_hint(out, "store")
        if chat.type == "groupchat":
            self._reflections[el.get("id", "")] = [_copy(e) for e in inside]
            if len(self._reflections) > 500:
                self._reflections.pop(next(iter(self._reflections)))
        return out, "omemo2" if namespaces == {NS2} else "omemo"

    # ================================================================== decrypting
    async def decrypt(self, session, el: ET.Element, inc: Incoming, is_pm: bool = False) -> None:
        pm = inc.pm
        acc = session.account
        inner, _wrapper = stanzas.unwrap(el)
        inc.encryption = "omemo2" if pm.omemo2 is not None else "omemo"
        group = pm.type == "groupchat"
        if group:
            room = self.core.muc.room(acc.id, util.bare(pm.from_jid))
            nick = util.resource(pm.from_jid)
            occ = None
            if room is not None:
                occ = room.by_occupant_id.get(pm.occupant_id) if pm.occupant_id else None
                occ = occ or room.by_nick.get(nick)
            sender = occ.real_jid if occ is not None and occ.real_jid else ""
            if not sender and pm.muc_user is not None and pm.muc_user.jid:
                sender = util.bare(pm.muc_user.jid)
            expect_to = {util.bare(pm.from_jid)}
        else:
            sender = util.bare(pm.from_jid) if not inc.outgoing else acc.jid
            expect_to = {acc.jid, util.bare(pm.to_jid or acc.jid)} if not inc.outgoing else {util.bare(inc.peer)}
        try:
            m = await self.manager(session)
        except Exception:
            inc.decrypt_error = _("Encryption is not ready yet on this device")
            return
        if inc.outgoing and group and pm.id in self._reflections:
            self._apply_content(inc, inner, self._reflections.pop(pm.id), True)
            return
        if not sender:
            inc.decrypt_error = _("Can't decrypt: this group does not show who sent the message")
            return
        if pm.omemo2 is None and pm.omemo is None:
            return
        if pm.omemo is not None and pm.omemo2 is None and not HAVE_OLDMEMO:
            inc.decrypt_error = _("This message uses legacy OMEMO, which is not installed here")
            return
        if not inc.outgoing:
            # A device list can be stale or was forgotten: without the sender's devices, legacy OMEMO cannot
            # even verify the message ("SenderNotFound").  Refresh before parsing, not after failing.
            with contextlib.suppress(Exception):
                await self.refresh(session, sender)

        async def _decrypt_once():
            if pm.omemo2 is not None:
                message = twomemo.etree.parse_message(pm.omemo2, sender)
            else:
                message = await oldmemo.etree.parse_message(pm.omemo, sender, acc.jid, m)
            plaintext, device, _key = await m.decrypt(message)
            return message, plaintext, device

        try:
            try:
                message, plaintext, device = await _decrypt_once()
            except SenderNotFound:
                # the sender's device list really was missing: fetch it and try once more
                with contextlib.suppress(Exception):
                    await self.refresh(session, sender, force=True)
                message, plaintext, device = await _decrypt_once()
        except MessageNotForUs:
            if self._omemo_is_key_exchange(pm):
                # Empty OMEMO messages only establish a session.  Another device can receive a copy of one
                # addressed to different devices; there is no content to show, so do not turn it into a red
                # "not encrypted for this device" message.
                inc.pm = stanzas.ParsedMessage(type=pm.type, from_jid=pm.from_jid, to_jid=pm.to_jid, id=pm.id,
                                               wrapper=pm.wrapper)
                return
            if group and inc.outgoing:
                inc.decrypt_error = _("Sent from this account before this device was added")
            else:
                inc.decrypt_error = _("This message was not encrypted for this device")
            return
        except SenderDistrusted:
            inc.decrypt_error = _("Sent from a device you distrusted; not shown")
            return
        except SenderNotFound:
            self._record_error("decrypt", sender, "SenderNotFound", acc.id)
            inc.decrypt_error = _("Could not decrypt: the sender's OMEMO device is not in its published "
                                  "device list. Ask them to send the message again.")
            return
        except Exception as e:
            log.info("OMEMO decryption failed from %s: %s", sender, e)
            self._record_error("decrypt", sender, "%s: %s" % (type(e).__name__, e), acc.id)
            inc.decrypt_error = _("Could not decrypt this message (%s)") % type(e).__name__
            self._maybe_schedule_self_heal(session, m, pm, sender, inc)
            return
        inc.sender_device = device.device_id
        inc.trust = trust.UI.get(device.trust_level_name, "undecided")
        await self.core.db.execute("INSERT INTO omemo_devices (account_id, jid, device_id, first_seen, last_message) "
                                   "VALUES (?, ?, ?, ?, ?) ON CONFLICT(account_id, jid, device_id) DO UPDATE SET "
                                   "last_message = excluded.last_message",
                                   (acc.id, sender, device.device_id, inc.when, inc.when))
        if device.trust_level_name == trust.UNDECIDED:
            key = (acc.id, sender)
            cur = self._reviewing.get(key)
            if cur is None or cur.done():
                aio.spawn(self.review(session, sender))
        if plaintext is None:
            inc.pm = stanzas.ParsedMessage(type=pm.type, from_jid=pm.from_jid, to_jid=pm.to_jid, id=pm.id,
                                           wrapper=pm.wrapper)   # key exchange only: nothing to show
            return
        if message.namespace == NS2:
            try:
                content, _stamp = sce.parse(plaintext, sender, expect_to)
            except sce.EnvelopeError as e:
                self._record_error("decrypt-sce", sender, str(e), acc.id)
                inc.decrypt_error = _("Rejected an encrypted message: %s") % e
                return
            self._apply_content(inc, inner, content, True)
        else:
            body = ET.Element("{%s}body" % stanzas.NS_CLIENT)
            body.text = plaintext.decode("utf-8", "replace")
            self._apply_content(inc, inner, [body], False)

    @staticmethod
    def _extract_sender_sid(pm: stanzas.ParsedMessage) -> tuple[str, int]:
        """Return (namespace, sender_device_id) from an incoming OMEMO element, or ('', 0)."""
        if pm.omemo2 is not None:
            header = pm.omemo2.find("{%s}header" % NS2)
            ns = NS2
        elif pm.omemo is not None:
            header = pm.omemo.find("{%s}header" % NS1)
            ns = NS1
        else:
            return "", 0
        raw = (header.get("sid") or "").strip() if header is not None else ""
        return (ns, int(raw)) if raw.isdigit() else (ns, 0)

    def _maybe_schedule_self_heal(self, session, m, pm: stanzas.ParsedMessage, sender: str, inc: Incoming) -> None:
        """Schedule a rate-limited OMEMO empty key-exchange self-heal on live decrypt failure."""
        aid = session.account.id
        if inc.mode != "live" or aid in self._history_syncing or not session.online:
            return
        ns, sid = self._extract_sender_sid(pm)
        if not ns or sid <= 0:
            return
        bare = util.bare(sender)
        key = (aid, bare, sid)
        now = time.monotonic()
        last = self._heal_cooldowns.get(key)
        if last is not None and (now - last) < SELF_HEAL_COOLDOWN_S:
            log.debug("OMEMO self-heal skipped for %s/%d (cooldown active)", bare, sid)
            return
        self._heal_cooldowns[key] = now
        aio.spawn(self._self_heal_session(session, m, bare, sid, ns))

    async def _self_heal_session(self, session, m, sender: str, sid: int, ns: str) -> None:
        """Send a silent empty OMEMO key-exchange message to recover a broken session."""
        aid = session.account.id
        try:
            own = (await m.get_own_device_information())[0]
            if sender == session.account.jid and sid == int(own.device_id):
                return
        except Exception:
            pass
        log.warning("OMEMO self-heal: sending empty key-exchange to %s/%d (%s)", sender, sid, ns)
        try:
            with contextlib.suppress(Exception):
                await self.refresh(session, sender, force=True)
            if hasattr(m, "replace_session"):
                await m.replace_session(ns, sender, sid)
                log.info("OMEMO self-heal: replaced session for %s/%d (%s)", sender, sid, ns)
                return
            if hasattr(m, "encrypt_empty"):
                msg = await m.encrypt_empty(ns, sender, sid)
                if msg is not None:
                    await type(m)._send_message(msg, sender)
                    log.info("OMEMO self-heal: sent empty key-exchange to %s/%d (%s)", sender, sid, ns)
                    return
            backend = getattr(m, "_ward_backends", {}).get(ns)
            if backend is not None:
                if hasattr(backend, "delete_session"):
                    with contextlib.suppress(Exception):
                        await backend.delete_session(sender, sid)
                if hasattr(backend, "encrypt_empty"):
                    bundle = await type(m)._download_bundle(ns, sender, sid)
                    msg = await backend.encrypt_empty(bundle)
                    if msg is not None:
                        await type(m)._send_message(msg, sender)
                        log.info("OMEMO self-heal: sent backend empty key-exchange to %s/%d (%s)", sender, sid, ns)
        except Exception as e:
            log.info("OMEMO self-heal failed for %s/%d: %s", sender, sid, e)
            self._record_error("self-heal", "%s/%d" % (sender, sid), str(e), aid)

    @staticmethod
    def _omemo_is_key_exchange(pm: stanzas.ParsedMessage) -> bool:
        """An empty OMEMO message: only a header and key material, with no payload to decrypt."""
        if pm.omemo2 is not None:
            payload = pm.omemo2.find("{%s}payload" % NS2)
            return payload is None or not (payload.text or "").strip()
        if pm.omemo is not None:
            header = pm.omemo.find("{%s}header" % NS1)
            payload = pm.omemo.find("{%s}payload" % NS1)
            iv = header.find("{%s}iv" % NS1) if header is not None else None
            return (payload is None or not (payload.text or "").strip()
                    or iv is None or not (iv.text or "").strip())
        return False

    @staticmethod
    def _apply_content(inc: Incoming, inner: ET.Element, content: list[ET.Element], replace_all: bool) -> None:
        """Rebuild the message with the decrypted content instead of the encrypted element and fallback body."""
        outer_markdown = inc.pm.markdown
        new = ET.Element(inner.tag, dict(inner.attrib))
        drop = {"{%s}encrypted" % stanzas.NS_OMEMO2, "{%s}encrypted" % stanzas.NS_OMEMO, "{%s}body" % stanzas.NS_CLIENT,
                "{%s}encryption" % stanzas.NS_EME}
        if replace_all:
            drop |= stanzas.SCE_CONTENT
        for child in inner:
            if child.tag not in drop:
                new.append(child)
        for c in content:
            new.append(c)
        pm = stanzas.parse(new)
        # Some clients mark Markdown on the outer message instead of inside the SCE content (Ward-Android does):
        # the re-parse would otherwise lose the flag and show "**bold**" and `code` literally.
        pm.markdown = pm.markdown or outer_markdown
        pm.wrapper = inc.pm.wrapper
        pm.stanza_ids = inc.pm.stanza_ids or pm.stanza_ids
        pm.delay = inc.pm.delay or pm.delay
        inc.pm = pm


def _copy(el: ET.Element) -> ET.Element:
    return copy.deepcopy(el)
