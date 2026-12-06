"""Ward Post-Quantum E2E service (PQXDH + SPQR over urn:ward:pq:0).

Follows OmemoService's lifecycle, PEP device/bundle publishing, blind-trust-before-verification
(BTBV) device review, XEP-0420 SCE wrapping, and empty key-exchange handling.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import logging
import secrets
import time
from typing import Any
from xml.etree import ElementTree as ET

from gi.repository import GObject

from ... import aio, util
from ...i18n import _
from .. import stanzas as core_stanzas
from ..chat import EncryptionBlocked, Incoming, OnlyThisDevice
from ..models import DeviceItem
from ..omemo import sce, trust
from ..pep import Pep
from . import ffi
from . import stanzas as pq_stanzas
from .storage import PqStorage

log = logging.getLogger("ward.pq")

OPEN = {"pubsub#access_model": "open", "pubsub#persist_items": "true"}
DEFAULT_OPKS = 100
DEFAULT_PQOPKS = 100
SELF_HEAL_COOLDOWN_S = 300.0


class PqNoPeerDevices(EncryptionBlocked):
    """Raised when a target or group recipient advertises zero Ward PQ devices."""
    pass


def _random_device_id() -> int:
    # 31-bit positive integer (1 .. 2^31 - 1)
    return secrets.randbelow(0x7FFFFFFE) + 1


class PqService(GObject.Object):
    __gsignals__ = {
        "new-devices": (GObject.SignalFlags.RUN_LAST, None, (object, str, object)),
        "devices-changed": (GObject.SignalFlags.RUN_LAST, None, (int, str)),
        "ready": (GObject.SignalFlags.RUN_LAST, None, (int,)),
    }

    def __init__(self, core):
        super().__init__()
        self.core = core
        self._identities: dict[int, dict[str, Any]] = {}
        self._own_bundles: dict[int, dict[str, Any]] = {}
        self._initializing: dict[int, asyncio.Task] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._refreshed: dict[int, set[str]] = {}
        self._devices: dict[tuple[int, str], list[dict[str, Any]]] = {}
        self._active_peers: set[tuple[int, str]] = set()
        self._reviewing: dict[tuple[int, str], asyncio.Task] = {}
        self._reflections: dict[str, list[ET.Element]] = {}
        self._bundle_cache: dict[tuple[int, str, int], dict[str, Any]] = {}
        self._history_syncing: set[int] = set()
        self._undecided_counts: dict[tuple[int, str], int] = {}
        self._heal_cooldowns: dict[tuple[int, str, int], float] = {}
        core.pep.register(
            pq_stanzas.NS_PQ_DEVICES,
            lambda s, f, i, r: self.on_devices_event(s, f, i, r),
        )

    def _record_error(self, op: str, target: str, detail: str, account_id: int = 0) -> None:
        e2e = getattr(self.core, "e2e", None)
        if e2e is not None and hasattr(e2e, "record_error"):
            ctx = "%s %s" % (op, target) if target else op
            e2e.record_error("pq", ctx, detail, account_id=account_id)

    @property
    def available(self) -> bool:
        return ffi.available()

    def btbv(self, account_id: int) -> bool:
        return self.core.settings["encryption.trust"] == "btbv"

    def _lock(self, account_id: int) -> asyncio.Lock:
        lock = self._locks.get(account_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[account_id] = lock
        return lock

    def _storage(self, account_id: int) -> PqStorage:
        return PqStorage(self.core.db, account_id)

    # ================================================================== lifecycle
    def attach(self, session) -> None:
        session.add_feature(pq_stanzas.NS_PQ_DEVICES + "+notify")
        session.connect("offline", lambda s: self._refreshed.pop(s.account.id, None))

    def ready(self, session) -> bool:
        return self.available and session.account.id in self._identities

    def has_peer_devices(self, account_id: int, jid: str) -> bool:
        """Synchronous check: True if this contact has active Ward PQ devices."""
        bare = util.bare(jid)
        devs = self._devices.get((account_id, bare))
        if devs is not None:
            return any(bool(d.get("active", 1)) for d in devs)
        return (account_id, bare) in self._active_peers

    async def load_cache(self) -> None:
        """Warm the synchronous peer/device cache from SQLite at startup."""
        if not self.core.db.is_open:
            return
        try:
            rows = await self.core.db.fetchall("SELECT * FROM pq_devices")
        except Exception:
            return
        by_peer: dict[tuple[int, str], list[dict[str, Any]]] = {}
        active: set[tuple[int, str]] = set()
        for r in rows:
            d = dict(r)
            key = (int(d["account_id"]), str(d["jid"]))
            by_peer.setdefault(key, []).append(d)
            if d.get("active", 1):
                active.add(key)
        self._devices.update(by_peer)
        self._active_peers.update(active)

    def drop_account(self, account_id: int) -> None:
        t = self._initializing.pop(account_id, None)
        if t is not None:
            t.cancel()
        self._identities.pop(account_id, None)
        self._own_bundles.pop(account_id, None)
        self._refreshed.pop(account_id, None)
        self._locks.pop(account_id, None)
        self._history_syncing.discard(account_id)
        for k in [k for k in self._devices if k[0] == account_id]:
            self._devices.pop(k, None)
        self._active_peers = {k for k in self._active_peers if k[0] != account_id}
        for k in [k for k in self._bundle_cache if k[0] == account_id]:
            self._bundle_cache.pop(k, None)
        for k in [k for k in self._undecided_counts if k[0] == account_id]:
            self._undecided_counts.pop(k, None)
        for k in [k for k in self._heal_cooldowns if k[0] == account_id]:
            self._heal_cooldowns.pop(k, None)
        for k in [k for k in self._reviewing if k[0] == account_id]:
            rt = self._reviewing.pop(k, None)
            if rt is not None:
                rt.cancel()

    def shutdown(self) -> None:
        for t in list(self._initializing.values()):
            t.cancel()
        self._initializing.clear()
        for t in list(self._reviewing.values()):
            t.cancel()
        self._reviewing.clear()
        self._identities.clear()
        self._own_bundles.clear()
        self._refreshed.clear()
        self._devices.clear()
        self._active_peers.clear()
        self._bundle_cache.clear()
        self._reflections.clear()
        self._locks.clear()
        self._history_syncing.clear()
        self._undecided_counts.clear()
        self._heal_cooldowns.clear()

    async def on_online(self, session, resumed: bool) -> None:
        if not self.available:
            return
        if resumed and self.ready(session):
            return
        try:
            await self.ensure_ready(session, publish=True)
        except Exception as e:
            log.warning("Ward PQ could not start for %s: %s", session.jid, e)

    async def ensure_ready(self, session, publish: bool = False) -> dict[str, Any]:
        """Load or create this account's PQ identity, rotating prekeys and publishing PEP if requested."""
        if not self.available:
            raise ffi.LoadError(ffi.load_error() or "libward_pq is not available")
        aid = session.account.id
        if aid in self._identities and not publish:
            return self._identities[aid]
        task = self._initializing.get(aid)
        if task is None:
            task = aio.spawn(self._init_account(session, publish=publish))
            self._initializing[aid] = task
        try:
            return await asyncio.shield(task)
        finally:
            if task.done():
                self._initializing.pop(aid, None)

    async def _init_account(self, session, publish: bool = False) -> dict[str, Any]:
        acc = session.account
        storage = self._storage(acc.id)
        async with self._lock(acc.id):
            identity = await storage.load_identity()
            bundle = None
            changed = False
            now_s = int(time.time())
            if identity is None:
                dev_id = _random_device_id()
                res = await aio.run_in_thread(
                    ffi.init_identity, dev_id, acc.jid, DEFAULT_OPKS, DEFAULT_PQOPKS
                )
                identity = res["identity_state"]
                bundle = res["bundle"]
                await storage.save_identity(identity)
                await storage.put("last_spk_rotation", now_s)
                await storage.put("own_label", "Ward")
                changed = True
            else:
                last_rot = int(await storage.get("last_spk_rotation", 0) or 0)
                rot_days = int(self.core.settings["advanced.spk_rotation_days"] or 7)
                thresh = int(self.core.settings["advanced.prekey_threshold"] or 25)
                rotate_spk = (now_s - last_rot) >= rot_days * 86400
                rot = await aio.run_in_thread(
                    ffi.rotate_prekeys,
                    identity, acc.jid,
                    thresh, DEFAULT_OPKS, thresh, DEFAULT_PQOPKS,
                    rotate_spk, rotate_spk,
                )
                if rot.get("changed"):
                    identity = rot["identity_state"]
                    bundle = rot["bundle"]
                    await storage.save_identity(identity)
                    if rotate_spk:
                        await storage.put("last_spk_rotation", now_s)
                    changed = True
                else:
                    bundle = await aio.run_in_thread(ffi.export_bundle, identity, acc.jid)

            self._identities[acc.id] = identity
            self._own_bundles[acc.id] = bundle
            own_dev_id = int(bundle["device_id"])
            own_label = str(await storage.get("own_label", "Ward") or "Ward")
            await storage.upsert_device(
                acc.jid, own_dev_id,
                label=own_label,
                trust=trust.VERIFIED,
                fingerprint=str(bundle.get("fingerprint") or ""),
                active=True,
                first_seen=now_s * 1000,
                verified_at=now_s * 1000,
            )

        if publish and session.online:
            with contextlib.suppress(Exception):
                await self._publish_own(session, bundle, own_label, force_bundle=changed or True)
            with contextlib.suppress(Exception):
                await self.refresh_devices(session, acc.jid, force=True)

        self.emit("ready", acc.id)
        for chat in self.core.chats.for_account(acc.id):
            self.core.e2e.refresh(chat)
        return identity

    async def _publish_own(self, session, bundle: dict[str, Any], label: str,
                           force_bundle: bool = True, force_devices: bool = False) -> None:
        dev_id = int(bundle["device_id"])
        if force_bundle:
            bundle_el = pq_stanzas.build_bundle(bundle)
            await Pep.publish(
                session,
                pq_stanzas.NS_PQ_BUNDLES + str(dev_id),
                bundle_el,
                "current",
                {**OPEN, "pubsub#max_items": "1"},
            )
        listed = await self._download_device_list(session, session.jid)
        if force_devices or listed.get(dev_id) != label:
            listed[dev_id] = label
            await Pep.publish(
                session,
                pq_stanzas.NS_PQ_DEVICES,
                pq_stanzas.build_device_list(listed),
                "current",
                {**OPEN, "pubsub#max_items": "1"},
            )

    def history_sync(self, session, started: bool) -> None:
        if started:
            self._history_syncing.add(session.account.id)
        else:
            self._history_syncing.discard(session.account.id)

    # ================================================================== devices, bundles, trust
    async def _download_device_list(self, session, jid: str) -> dict[int, str]:
        try:
            items = await Pep.get_items(session, util.bare(jid), pq_stanzas.NS_PQ_DEVICES, max_items=1)
        except Exception as e:
            if getattr(e, "condition", "") in ("item-not-found", "service-unavailable", "feature-not-implemented"):
                return {}
            raise
        if not items or len(items[0]) == 0:
            return {}
        try:
            return pq_stanzas.parse_device_list(items[0][0])
        except Exception as e:
            log.info("malformed PQ device list of %s: %s", jid, e)
            return {}

    async def on_devices_event(self, session, frm: str, items, retracted) -> None:
        if not self.available:
            return
        bare = util.bare(frm)
        listed: dict[int, str] = {}
        if items:
            el = items[-1]
            child = el[0] if len(el) else None
            if child is not None:
                try:
                    listed = pq_stanzas.parse_device_list(child)
                except Exception as e:
                    log.info("malformed PQ PEP device list from %s: %s", bare, e)
                    return
        elif not retracted:
            return

        storage = self._storage(session.account.id)
        now_ms = int(time.time() * 1000)
        await storage.put("device_list:%s" % bare, {str(k): v for k, v in listed.items()})
        await storage.sync_active_devices(bare, listed, now_ms)
        self._refreshed.setdefault(session.account.id, set()).add(bare)
        await self._ensure_fingerprints(session, bare, list(listed))
        await self.review(session, bare)

    async def refresh_devices(self, session, jid: str, force: bool = False) -> dict[int, str]:
        bare = util.bare(jid)
        done = self._refreshed.setdefault(session.account.id, set())
        storage = self._storage(session.account.id)
        if bare in done and not force:
            cached = await storage.get("device_list:%s" % bare, {})
            return {int(k): str(v) for k, v in cached.items()}
        try:
            listed = await self._download_device_list(session, bare)
        except Exception as e:
            log.debug("PQ device list of %s: %s", bare, e)
            done.add(bare)
            return {}
        now_ms = int(time.time() * 1000)
        await storage.put("device_list:%s" % bare, {str(k): v for k, v in listed.items()})
        await storage.sync_active_devices(bare, listed, now_ms)
        done.add(bare)
        await self._ensure_fingerprints(session, bare, list(listed))
        await self.review(session, bare)
        return listed

    async def _ensure_fingerprints(self, session, bare_jid: str, device_ids: list[int]) -> None:
        if not self.available:
            return
        storage = self._storage(session.account.id)
        for dev_id in device_ids:
            dev = await storage.get_device(bare_jid, dev_id)
            if dev is None or not dev.get("fingerprint"):
                bundle = await self.fetch_bundle(session, bare_jid, dev_id)
                if bundle is not None:
                    fp = str(bundle.get("fingerprint") or "")
                    await storage.upsert_device(bare_jid, dev_id, fingerprint=fp)

    async def fetch_bundle(self, session, jid: str, device_id: int, force: bool = False) -> dict[str, Any] | None:
        bare = util.bare(jid)
        dev_id = int(device_id)
        cache_key = (session.account.id, bare, dev_id)
        if not force and cache_key in self._bundle_cache:
            return self._bundle_cache[cache_key]
        try:
            items = await Pep.get_items(session, bare, pq_stanzas.NS_PQ_BUNDLES + str(dev_id), max_items=1)
        except Exception as e:
            log.debug("PQ bundle fetch for %s/%d failed: %s", bare, dev_id, e)
            return None
        if not items or len(items[0]) == 0:
            return None
        try:
            bundle = pq_stanzas.parse_bundle(items[0][0], device_id=dev_id)
        except Exception as e:
            log.warning("malformed PQ bundle for %s/%d: %s", bare, dev_id, e)
            return None
        try:
            ver = await aio.run_in_thread(ffi.verify_bundle, session.jid, bare, dev_id, bundle)
        except Exception as e:
            log.warning("PQ bundle verification failed for %s/%d: %s", bare, dev_id, e)
            return None
        if not ver.get("valid"):
            log.warning("invalid PQ bundle for %s/%d: %s", bare, dev_id, ver.get("reason"))
            return None
        if ver.get("fingerprint"):
            bundle["fingerprint"] = ver["fingerprint"]
        self._bundle_cache[cache_key] = bundle
        return bundle

    async def review(self, session, jid: str) -> list[dict[str, Any]]:
        bare = util.bare(jid)
        key = (session.account.id, bare)
        existing = self._reviewing.get(key)
        if existing is not None and not existing.done():
            return await existing
        task = asyncio.ensure_future(self._do_review(session, bare))
        self._reviewing[key] = task
        try:
            return await task
        finally:
            if self._reviewing.get(key) is task:
                self._reviewing.pop(key, None)

    async def _do_review(self, session, bare: str) -> list[dict[str, Any]]:
        acc = session.account
        storage = self._storage(acc.id)
        devices = await storage.list_devices(bare)
        own_id = self._own_device_id(acc.id)
        verified = any(d["trust"] == trust.VERIFIED for d in devices)
        undecided: list[dict[str, Any]] = []
        for d in devices:
            if not d.get("active", 1) or d["trust"] != trust.UNDECIDED:
                continue
            if bare == acc.jid and own_id is not None and d["device_id"] != own_id and self.btbv(acc.id):
                await storage.set_trust(bare, d["device_id"], trust.BLIND)
            elif self.btbv(acc.id) and not verified:
                await storage.set_trust(bare, d["device_id"], trust.BLIND)
            elif not (bare == acc.jid and d["device_id"] == own_id):
                undecided.append(d)
        devices = await storage.list_devices(bare)
        self._devices[(acc.id, bare)] = devices
        if any(d.get("active", 1) for d in devices):
            self._active_peers.add((acc.id, bare))
        else:
            self._active_peers.discard((acc.id, bare))
        self.emit("devices-changed", acc.id, bare)
        prev_undecided = self._undecided_counts.get((acc.id, bare), 0)
        self._undecided_counts[(acc.id, bare)] = len(undecided)
        chat = self.core.chats.find(acc.id, bare, "chat")
        if chat is not None:
            chat.new_devices = max(0, chat.new_devices - prev_undecided + len(undecided))
            self.core.e2e.refresh(chat)
        if undecided:
            self.emit("new-devices", chat, bare, [self._item(acc, d, own_id) for d in undecided])
        return devices

    def _own_device_id(self, account_id: int) -> int | None:
        b = self._own_bundles.get(account_id)
        if b is not None and b.get("device_id") is not None:
            return int(b["device_id"])
        ident = self._identities.get(account_id)
        if ident is not None and ident.get("device_id") is not None:
            return int(ident["device_id"])
        return None

    def _item(self, acc, d: dict[str, Any], own_id: int | None) -> DeviceItem:
        fp = str(d.get("fingerprint") or "")
        versions = "Ward PQ" if fp else "Ward PQ, %s" % _("invalid key")
        active = bool(d.get("active", 1))
        return DeviceItem(
            jid=d["jid"],
            device_id=int(d["device_id"]),
            fingerprint=fp,
            label=d.get("label") or "",
            trust=trust.UI.get(d.get("trust") or trust.UNDECIDED, "undecided"),
            active=active,
            inactive=not active,
            own=d["jid"] == acc.jid,
            this_device=own_id is not None and int(d["device_id"]) == own_id,
            versions=versions,
            first_seen=int(d.get("first_seen") or 0),
            last_used=int(d.get("last_message") or 0),
            kind="pq",
        )

    async def list_devices(self, session, jid: str, refresh: bool = True) -> list[DeviceItem]:
        bare = util.bare(jid)
        if self.available:
            await self.ensure_ready(session, publish=False)
        if refresh and session.online and self.available:
            await self.refresh_devices(session, bare)
        devices = await self._storage(session.account.id).list_devices(bare)
        own_id = self._own_device_id(session.account.id)
        inactive_days = int(self.core.settings["encryption.inactive_days"] or 0)
        out: list[DeviceItem] = []
        for d in devices:
            it = self._item(session.account, d, own_id)
            if inactive_days and it.last_used and time.time() * 1000 - it.last_used > inactive_days * 86400000:
                it.inactive = True
            out.append(it)
        return out

    async def own_fingerprint(self, session) -> tuple[int, str]:
        await self.ensure_ready(session, publish=False)
        b = self._own_bundles[session.account.id]
        return int(b["device_id"]), str(b.get("fingerprint") or "")

    async def trust_device(self, session, jid: str, device_id: int, level: str) -> None:
        bare = util.bare(jid)
        verified_at = int(time.time() * 1000) if level == trust.VERIFIED else None
        await self._storage(session.account.id).set_trust(bare, int(device_id), level, verified_at=verified_at)
        await self.review(session, bare)

    set_trust = trust_device

    async def set_label(self, session, label: str) -> None:
        await self.ensure_ready(session, publish=False)
        clean = label.strip() or "Ward"
        storage = self._storage(session.account.id)
        await storage.put("own_label", clean)
        own_id = self._own_device_id(session.account.id)
        if own_id is not None:
            await storage.upsert_device(session.jid, own_id, label=clean)
            if session.online:
                bundle = self._own_bundles[session.account.id]
                await self._publish_own(session, bundle, clean, force_bundle=False)
        await self.review(session, session.jid)

    async def remove_own_device(self, session, device_id: int) -> None:
        await self.ensure_ready(session, publish=False)
        own_id = self._own_device_id(session.account.id)
        if own_id is not None and int(device_id) == own_id:
            raise ValueError("cannot remove this device")
        listed = await self._download_device_list(session, session.jid)
        if int(device_id) in listed:
            del listed[int(device_id)]
            await Pep.publish(
                session, pq_stanzas.NS_PQ_DEVICES, pq_stanzas.build_device_list(listed),
                "current", {**OPEN, "pubsub#max_items": "1"},
            )
        with contextlib.suppress(Exception):
            await Pep.delete_node(session, pq_stanzas.NS_PQ_BUNDLES + str(int(device_id)))
        await self._storage(session.account.id).sync_active_devices(session.jid, listed, int(time.time() * 1000))
        await self.review(session, session.jid)

    async def remove_inactive_own_devices(self, session) -> int:
        n = 0
        for d in await self.list_devices(session, session.jid):
            if d.inactive and not d.this_device:
                await self.remove_own_device(session, int(d.device_id))
                n += 1
        return n

    async def forget_contact(self, session, jid: str) -> int:
        bare = util.bare(jid)
        aid = session.account.id
        removed = await self._storage(aid).forget_contact(bare)
        self._devices.pop((aid, bare), None)
        self._active_peers.discard((aid, bare))
        self._refreshed.get(aid, set()).discard(bare)
        for k in [k for k in self._bundle_cache if k[0] == aid and k[1] == bare]:
            self._bundle_cache.pop(k, None)
        self.emit("devices-changed", aid, bare)
        chat = self.core.chats.find(aid, bare, "chat")
        if chat is not None:
            self.core.e2e.refresh(chat)
        return removed

    async def reset_identity(self, session) -> None:
        aid = session.account.id
        old_id = self._own_device_id(aid)
        async with self._lock(aid):
            await self._storage(aid).wipe()
            self._identities.pop(aid, None)
            self._own_bundles.pop(aid, None)
            self._refreshed.pop(aid, None)
            self._devices = {k: v for k, v in self._devices.items() if k[0] != aid}
            self._active_peers = {k for k in self._active_peers if k[0] != aid}
            self._bundle_cache = {k: v for k, v in self._bundle_cache.items() if k[0] != aid}
        if old_id is not None and session.online:
            with contextlib.suppress(Exception):
                listed = await self._download_device_list(session, session.jid)
                if old_id in listed:
                    del listed[old_id]
                    await Pep.publish(
                        session, pq_stanzas.NS_PQ_DEVICES, pq_stanzas.build_device_list(listed),
                        "current", {**OPEN, "pubsub#max_items": "1"},
                    )
            with contextlib.suppress(Exception):
                await Pep.delete_node(session, pq_stanzas.NS_PQ_BUNDLES + str(old_id))
        await self.ensure_ready(session, publish=session.online)

    async def repair(self, session) -> str:
        """Repair Ward PQ while preserving this device's identity key, device ID, and verified fingerprints.

        Rotates SPK/PQSPK, refills OPKs/PQOPKs to DEFAULT_OPKS/DEFAULT_PQOPKS, clears stored peer PQ
        sessions so peers cleanly re-handshake via PQXDH, and republishes the fresh bundle and device
        list to PEP.
        """
        if not self.available:
            raise ffi.LoadError(ffi.load_error() or "libward_pq is not available")
        await self.ensure_ready(session, publish=False)
        acc = session.account
        aid = acc.id
        storage = self._storage(aid)
        now_s = int(time.time())

        async with self._lock(aid):
            identity = self._identities[aid]
            rot = await aio.run_in_thread(
                ffi.rotate_prekeys,
                identity, acc.jid,
                DEFAULT_OPKS, DEFAULT_OPKS, DEFAULT_PQOPKS, DEFAULT_PQOPKS,
                True, True,
            )
            identity = rot["identity_state"]
            bundle = rot["bundle"]
            await storage.save_identity(identity)
            await storage.put("last_spk_rotation", now_s)
            self._identities[aid] = identity
            self._own_bundles[aid] = bundle
            cleared = await storage.clear_sessions()
            for k in [k for k in self._bundle_cache if k[0] == aid]:
                self._bundle_cache.pop(k, None)
            for k in [k for k in self._heal_cooldowns if k[0] == aid]:
                self._heal_cooldowns.pop(k, None)
            own_label = str(await storage.get("own_label", "Ward") or "Ward")

        dev_id = int(bundle["device_id"])
        opk_count = len(bundle.get("opks") or ())
        pqopk_count = len(bundle.get("pqopks") or ())
        published = False
        if session.online:
            await self._publish_own(session, bundle, own_label, force_bundle=True, force_devices=True)
            published = True
            with contextlib.suppress(Exception):
                await self.refresh_devices(session, acc.jid, force=True)

        log.info(
            "Ward PQ repaired for %s (device %d): cleared %d session(s), %d OPKs, %d PQOPKs, published=%s",
            acc.jid, dev_id, cleared, opk_count, pqopk_count, published,
        )
        if published:
            return _(
                "Ward PQ repaired (device %(dev)d): rotated prekeys (%(opks)d OPKs, %(pqopks)d PQOPKs), "
                "cleared %(sessions)d session(s), and republished to PEP."
            ) % {"dev": dev_id, "opks": opk_count, "pqopks": pqopk_count, "sessions": cleared}
        return _(
            "Ward PQ repaired locally (device %(dev)d): rotated prekeys (%(opks)d OPKs, %(pqopks)d PQOPKs), "
            "cleared %(sessions)d session(s). Reconnect to republish to PEP."
        ) % {"dev": dev_id, "opks": opk_count, "pqopks": pqopk_count, "sessions": cleared}

    async def diagnostics(self, session) -> dict[str, Any]:
        """Collect Ward PQ health metrics including a live PEP check."""
        info: dict[str, Any] = {
            "available": self.available,
            "ready": False,
            "device_id": None,
            "fingerprint": "",
            "opk_count": 0,
            "pqopk_count": 0,
            "session_count": 0,
            "last_spk_rotation": 0,
            "last_spk_rotation_age_s": None,
            "pep_checked": False,
            "pep_listed": False,
            "pep_device_count": 0,
            "pep_bundle_present": False,
            "pep_error": "",
        }
        if not self.available:
            return info
        acc = session.account
        try:
            await self.ensure_ready(session, publish=False)
        except Exception as e:
            info["pep_error"] = str(e)
            return info

        info["ready"] = self.ready(session)
        storage = self._storage(acc.id)
        async with self._lock(acc.id):
            identity = self._identities.get(acc.id)
            if identity is not None:
                bundle = await aio.run_in_thread(ffi.export_bundle, identity, acc.jid)
                self._own_bundles[acc.id] = bundle
            else:
                bundle = self._own_bundles.get(acc.id)
        if bundle is not None:
            info["device_id"] = int(bundle["device_id"])
            info["fingerprint"] = str(bundle.get("fingerprint") or "")
            info["opk_count"] = len(bundle.get("opks") or ())
            info["pqopk_count"] = len(bundle.get("pqopks") or ())
        info["session_count"] = await storage.count_sessions()
        last_rot = int(await storage.get("last_spk_rotation", 0) or 0)
        info["last_spk_rotation"] = last_rot
        if last_rot > 0:
            info["last_spk_rotation_age_s"] = max(0, int(time.time()) - last_rot)

        if session.online and info["device_id"] is not None:
            info["pep_checked"] = True
            try:
                listed = await self._download_device_list(session, session.jid)
                info["pep_device_count"] = len(listed)
                info["pep_listed"] = info["device_id"] in listed
            except Exception as e:
                info["pep_error"] = str(e)
            try:
                items = await Pep.get_items(
                    session, util.bare(session.jid),
                    pq_stanzas.NS_PQ_BUNDLES + str(info["device_id"]),
                    max_items=1,
                )
                info["pep_bundle_present"] = bool(items and len(items[0]) > 0)
            except Exception as e:
                if not info["pep_error"]:
                    info["pep_error"] = str(e)
        return info

    async def verification_uri(self, session) -> str:
        from ..uri import build_xmpp

        await self.ensure_ready(session, publish=False)
        devices = await self.list_devices(session, session.jid, refresh=False)
        fps: dict[int, str] = {}
        for d in devices:
            if (d.this_device or d.trust == "verified") and d.fingerprint:
                fps[int(d.device_id)] = d.fingerprint
        if not fps:
            raise ValueError(_("This device has no usable Ward PQ identity key"))
        return build_xmpp(session.jid, pq=fps)

    async def verify_uri(self, session, uri) -> tuple[int, int]:
        jid = util.bare(uri.jid)
        if session.online:
            await self.refresh_devices(session, jid, force=True)
        devices = {d["device_id"]: d for d in await self._storage(session.account.id).list_devices(jid)}
        ok = bad = 0
        now_ms = int(time.time() * 1000)
        for dev_id, fp in (getattr(uri, "pq", None) or {}).items():
            d = devices.get(int(dev_id))
            if d is not None and str(d.get("fingerprint") or "").lower() == fp.lower():
                await self._storage(session.account.id).set_trust(jid, int(dev_id), trust.VERIFIED, verified_at=now_ms)
                ok += 1
            else:
                bad += 1
        await self.review(session, jid)
        return ok, bad

    # ================================================================== backups
    async def export_trust(self, passphrase: str) -> bytes:
        entries = []
        for acc in self.core.accounts.list():
            for d in await self._storage(acc.id).list_devices():
                if d.get("fingerprint"):
                    entries.append(trust.TrustEntry(d["jid"], d["fingerprint"], d["trust"]))
        return await aio.run_in_thread(trust.export_trust, entries, passphrase)

    async def import_trust(self, blob: bytes, passphrase: str) -> int:
        entries = await aio.run_in_thread(trust.import_trust, blob, passphrase)
        wanted = {(e.jid, e.fingerprint): e.level for e in entries}
        n = 0
        now_ms = int(time.time() * 1000)
        for acc in self.core.accounts.list():
            storage = self._storage(acc.id)
            for d in await storage.list_devices():
                lvl = wanted.get((d["jid"], str(d.get("fingerprint") or "").lower()))
                if lvl and lvl != d["trust"]:
                    await storage.set_trust(
                        d["jid"], int(d["device_id"]), lvl,
                        verified_at=now_ms if lvl == trust.VERIFIED else None,
                    )
                    n += 1
        return n

    async def export_device(self, session, passphrase: str) -> bytes:
        await self.ensure_ready(session, publish=False)
        data = await self._storage(session.account.id).dump()
        return await aio.run_in_thread(trust.seal, {"jid": session.jid, "pq_store": data}, passphrase, "pq-device")

    async def import_device(self, session, blob: bytes, passphrase: str) -> None:
        payload = await aio.run_in_thread(trust.unseal, blob, passphrase, "pq-device")
        jid = payload.get("jid")
        if not isinstance(jid, str) or util.bare(jid) != session.jid:
            raise trust.BackupError(_("This file belongs to another account"))
        store = payload.get("pq_store")
        if not isinstance(store, dict) or not store or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in store.items()
        ):
            raise trust.BackupError(_("This file is damaged"))
        storage = self._storage(session.account.id)
        previous = await storage.dump()
        await storage.replace_all(store)
        self._identities.pop(session.account.id, None)
        self._own_bundles.pop(session.account.id, None)
        try:
            await self.ensure_ready(session, publish=session.online)
        except Exception:
            await storage.replace_all(previous)
            self._identities.pop(session.account.id, None)
            self._own_bundles.pop(session.account.id, None)
            raise

    # ================================================================== chat header state
    def describe(self, chat) -> tuple[str, str]:
        if not self.available:
            return "blocked", _("Ward PQ encryption is not available")
        acc = self.core.accounts.get(chat.account_id)
        if acc is None or acc.id not in self._identities:
            return "pq", _("Ward PQ (PQXDH + SPQR)")
        if chat.type == "groupchat":
            return "pq", _("Ward PQ (PQXDH + SPQR)")
        jid = chat.jid if chat.type == "chat" else ""
        devices = self._devices.get((acc.id, jid))
        if devices is None:
            return "pq", _("Ward PQ (PQXDH + SPQR)")
        name = chat.name or chat.jid
        active = [d for d in devices if d.get("active", 1)]
        if not active:
            return "blocked", _("%s has no Ward PQ keys. Use OMEMO or turn encryption off for this chat.") % name
        usable = [d for d in active if d.get("trust") in trust.ENCRYPT_TO and d.get("fingerprint")]
        if not usable:
            return "blocked", _("None of %s's Ward PQ devices is trusted yet. Verify or trust a device to write.") % name
        return "pq", _("Ward PQ (PQXDH + SPQR)")

    # ================================================================== encrypting
    def _recipients(self, chat) -> set[str]:
        if chat.type == "groupchat":
            return self.core.muc.encryption_recipients(chat)
        if chat.type == "pm":
            return set()
        return {chat.jid}

    async def encrypt(self, session, chat, el: ET.Element) -> tuple[ET.Element, str]:
        if not self.available:
            raise EncryptionBlocked(_("Ward PQ encryption is not available"))
        await self.ensure_ready(session, publish=False)
        acc = session.account
        recipients = self._recipients(chat)
        if not recipients and chat.type != "groupchat":
            raise EncryptionBlocked(_("Private messages in groups cannot be encrypted"))

        targets = set(recipients)
        if chat.type != "pm" and targets:
            targets.add(acc.jid)

        await asyncio.gather(*(self.refresh_devices(session, jid) for jid in (targets | {acc.jid})))

        storage = self._storage(acc.id)
        own_id = self._own_device_id(acc.id)
        eligible: list[tuple[str, int]] = []
        undecided_peers: set[str] = set()
        missing_peers: set[str] = set()
        no_device_peers: set[str] = set()

        for jid in sorted(targets):
            devs = await storage.list_devices(jid)
            active = [d for d in devs if d.get("active", 1) and not (jid == acc.jid and d["device_id"] == own_id)]
            usable = [d for d in active if d.get("trust") in trust.ENCRYPT_TO and d.get("fingerprint")]
            if usable:
                for d in usable:
                    eligible.append((jid, int(d["device_id"])))
            elif jid in recipients:
                if not active:
                    no_device_peers.add(jid)
                elif any(d.get("trust") == trust.UNDECIDED for d in active):
                    undecided_peers.add(jid)
                else:
                    missing_peers.add(jid)

        if not eligible:
            if targets == {acc.jid}:
                raise OnlyThisDevice()
            if not recipients and chat.type == "groupchat":
                raise EncryptionBlocked(_("No other members in this group have Ward PQ keys yet."))
            if undecided_peers:
                raise EncryptionBlocked(_("Not sent: decide about the new Ward PQ devices first"))
            if missing_peers:
                names = ", ".join(sorted(missing_peers))
                raise EncryptionBlocked(_("Not sent: %s has no trusted Ward PQ device.") % names)
            names = ", ".join(sorted(no_device_peers or recipients))
            raise PqNoPeerDevices(_("Not sent: %s has no Ward PQ device.") % names)

        if missing_peers or undecided_peers or no_device_peers:
            if undecided_peers and not missing_peers:
                raise EncryptionBlocked(_("Not sent: decide about %s's new Ward PQ devices first")
                                        % ", ".join(sorted(undecided_peers)))
            if missing_peers or undecided_peers:
                names = ", ".join(sorted(missing_peers | undecided_peers | no_device_peers))
                raise EncryptionBlocked(_("Not sent: %s has no trusted Ward PQ device.") % names)
            names = ", ".join(sorted(no_device_peers))
            raise PqNoPeerDevices(_("Not sent: %s has no Ward PQ device.") % names)

        inside, outside = core_stanzas.split_content(el)
        plaintext = sce.build([copy.deepcopy(e) for e in inside], chat.jid, acc.jid)
        plaintext_b64 = base64.b64encode(plaintext).decode("ascii")

        res, used_own_id = await self._encrypt_payload(session, storage, acc.jid, plaintext_b64, eligible)

        out = ET.Element(el.tag, dict(el.attrib))
        out.append(pq_stanzas.build_encrypted(used_own_id, res["envelopes"], res.get("payload_b64")))
        for o in outside:
            if o.tag != "{%s}body" % core_stanzas.NS_CLIENT:
                out.append(o)
        pq_stanzas.add_eme(out)
        core_stanzas.set_body(out, pq_stanzas.FALLBACK_BODY)
        if out.find("{%s}store" % core_stanzas.NS_HINTS) is None:
            core_stanzas.add_hint(out, "store")

        if chat.type == "groupchat":
            self._reflections[el.get("id", "")] = [copy.deepcopy(e) for e in inside]
            if len(self._reflections) > 500:
                self._reflections.pop(next(iter(self._reflections)))
        return out, "pq"

    async def send_key_exchange(self, session, jid: str, device_id: int) -> None:
        """Send an empty Ward PQ key-exchange message (payload_b64 is None)."""
        if not self.available:
            return
        await self.ensure_ready(session, publish=False)
        bare = util.bare(jid)
        storage = self._storage(session.account.id)
        res, own_id = await self._encrypt_payload(session, storage, session.jid, "", [(bare, int(device_id))])
        el = session.new_message(bare, "chat", util.random_id(16))
        el.append(pq_stanzas.build_encrypted(own_id, res["envelopes"], res.get("payload_b64")))
        core_stanzas.add_hint(el, "store")
        session.send(el)

    async def _encrypt_payload(self, session, storage: PqStorage, own_jid: str, plaintext_b64: str,
                               targets: list[tuple[str, int]]) -> tuple[dict[str, Any], int]:
        aid = session.account.id
        async with self._lock(aid):
            identity = self._identities[aid]
            own_id = int(self._own_bundles[aid]["device_id"])
            sessions_map = await storage.load_sessions_for(targets)
            final_targets: list[dict[str, Any]] = []
            for jid, dev_id in targets:
                key = "%s:%d" % (util.bare(jid), dev_id)
                if key not in sessions_map:
                    bundle = await self.fetch_bundle(session, jid, dev_id, force=True)
                    if bundle is None:
                        continue
                    init_res = await aio.run_in_thread(
                        ffi.init_session, identity, own_jid, jid, dev_id, bundle
                    )
                    sessions_map[key] = init_res["session_state"]
                    if init_res.get("peer_fingerprint"):
                        await storage.upsert_device(jid, dev_id, fingerprint=init_res["peer_fingerprint"])
                final_targets.append({"jid": util.bare(jid), "device_id": dev_id})

            if not final_targets:
                self._record_error("encrypt", ",".join(j for j, _ in targets), "no valid prekey bundles", aid)
                raise EncryptionBlocked(_("Could not fetch valid Ward PQ prekey bundles for recipients"))

            try:
                res = await aio.run_in_thread(
                    ffi.encrypt, identity, sessions_map, own_jid, plaintext_b64, final_targets
                )
            except Exception as e:
                self._record_error("encrypt", ",".join(t["jid"] for t in final_targets), str(e), aid)
                raise
            await storage.save_encrypted_state(res.get("updated_sessions") or {})
            return res, own_id

    # ================================================================== decrypting
    async def decrypt(self, session, el: ET.Element, inc: Incoming, is_pm: bool = False) -> None:
        pm = inc.pm
        acc = session.account
        inner, _wrapper = core_stanzas.unwrap(el)
        inc.encryption = "pq"

        if not self.available:
            inc.decrypt_error = _("This message is encrypted with Ward PQ, which is not available here")
            return
        if pm.pq is None:
            return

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
            await self.ensure_ready(session, publish=False)
        except Exception:
            inc.decrypt_error = _("Ward PQ encryption is not ready yet on this device")
            return

        if inc.outgoing and group and pm.id in self._reflections:
            self._apply_content(inc, inner, self._reflections.pop(pm.id))
            return
        if not sender:
            inc.decrypt_error = _("Can't decrypt: this group does not show who sent the message")
            return

        try:
            parsed = pq_stanzas.parse_encrypted(pm.pq)
        except Exception as e:
            inc.decrypt_error = _("Malformed Ward PQ message (%s)") % e
            return

        own_id = self._own_device_id(acc.id)
        if own_id is None:
            inc.decrypt_error = _("Ward PQ identity is not ready")
            return
        key_el = parsed.find_key(acc.jid, own_id)
        if key_el is None:
            if pq_stanzas.is_key_exchange(pm.pq):
                inc.pm = core_stanzas.ParsedMessage(
                    type=pm.type, from_jid=pm.from_jid, to_jid=pm.to_jid, id=pm.id, wrapper=pm.wrapper
                )
                return
            if group and inc.outgoing:
                inc.decrypt_error = _("Sent from this account before this device was added")
            else:
                inc.decrypt_error = _("This message was not encrypted for this device")
            return

        storage = self._storage(acc.id)
        dev_row = await storage.get_device(sender, parsed.sid)
        if dev_row is not None and dev_row.get("trust") == trust.DISTRUSTED:
            inc.decrypt_error = _("Sent from a device you distrusted; not shown")
            return

        need_rotate = False
        decrypt_failed = False
        async with self._lock(acc.id):
            identity = self._identities[acc.id]
            sess_state = await storage.load_session(sender, parsed.sid)
            try:
                res = await aio.run_in_thread(
                    ffi.decrypt,
                    identity,
                    sess_state,
                    acc.jid,
                    sender,
                    parsed.sid,
                    key_el.kex,
                    key_el.envelope_b64,
                    parsed.payload_b64,
                )
            except Exception as e:
                log.info("Ward PQ decryption failed from %s/%d: %s", sender, parsed.sid, e)
                self._record_error("decrypt", "%s/%d" % (sender, parsed.sid), str(e), acc.id)
                inc.decrypt_error = _("Could not decrypt this message (%s)") % e
                decrypt_failed = True

            if not decrypt_failed:
                new_identity = res["identity_state"]
                new_session = res["session_state"]
                self._identities[acc.id] = new_identity
                await storage.save_encrypted_state(
                    {"%s:%d" % (sender, parsed.sid): new_session},
                    identity_state=new_identity,
                )
                if res.get("consumed_opk_id") is not None or res.get("consumed_pqopk_id") is not None:
                    need_rotate = True

        if decrypt_failed:
            self._maybe_schedule_self_heal(session, sender, parsed.sid, own_id, inc)
            return

        sender_fp = str(res.get("sender_fingerprint") or "")
        await storage.upsert_device(
            sender, parsed.sid,
            fingerprint=sender_fp or None,
            active=True,
            first_seen=inc.when,
            last_message=inc.when,
        )
        dev_row = await storage.get_device(sender, parsed.sid)
        dev_trust = (dev_row or {}).get("trust") or trust.UNDECIDED
        if dev_trust == trust.UNDECIDED:
            key = (acc.id, sender)
            cur = self._reviewing.get(key)
            if cur is None or cur.done():
                aio.spawn(self.review(session, sender))
            dev_row = await storage.get_device(sender, parsed.sid)
            dev_trust = (dev_row or {}).get("trust") or trust.UNDECIDED

        inc.sender_device = parsed.sid
        inc.trust = trust.UI.get(dev_trust, "undecided")

        if need_rotate and acc.id not in self._history_syncing:
            aio.spawn(self._maybe_refill_prekeys(session))

        pt_b64 = res.get("plaintext_b64")
        if pt_b64 is None:
            inc.pm = core_stanzas.ParsedMessage(
                type=pm.type, from_jid=pm.from_jid, to_jid=pm.to_jid, id=pm.id, wrapper=pm.wrapper
            )
            return

        plaintext = base64.b64decode(pt_b64)
        try:
            content, _stamp = sce.parse(plaintext, sender, expect_to)
        except sce.EnvelopeError as e:
            self._record_error("decrypt-sce", "%s/%d" % (sender, parsed.sid), str(e), acc.id)
            inc.decrypt_error = _("Rejected an encrypted message: %s") % e
            return
        self._apply_content(inc, inner, content)

    def _maybe_schedule_self_heal(self, session, sender: str, sender_sid: int, own_id: int, inc: Incoming) -> None:
        """Schedule a rate-limited PQ session self-heal on live decrypt failure."""
        aid = session.account.id
        if inc.mode != "live" or aid in self._history_syncing or not session.online:
            return
        if sender == session.account.jid and sender_sid == own_id:
            return
        bare = util.bare(sender)
        key = (aid, bare, int(sender_sid))
        now = time.monotonic()
        last = self._heal_cooldowns.get(key)
        if last is not None and (now - last) < SELF_HEAL_COOLDOWN_S:
            log.debug("Ward PQ self-heal skipped for %s/%d (cooldown active)", bare, sender_sid)
            return
        self._heal_cooldowns[key] = now
        aio.spawn(self._self_heal_session(session, bare, int(sender_sid)))

    async def _self_heal_session(self, session, sender: str, sender_sid: int) -> None:
        """Drop a broken PQ session, force-refresh the peer's bundle, and send an empty key-exchange."""
        aid = session.account.id
        storage = self._storage(aid)
        log.warning("Ward PQ self-heal: resetting session and sending empty key-exchange to %s/%d", sender, sender_sid)
        try:
            async with self._lock(aid):
                await storage.delete_session(sender, sender_sid)
                self._bundle_cache.pop((aid, sender, sender_sid), None)
            bundle = await self.fetch_bundle(session, sender, sender_sid, force=True)
            if bundle is None:
                log.info("Ward PQ self-heal: no valid bundle found for %s/%d", sender, sender_sid)
                return
            await self.send_key_exchange(session, sender, sender_sid)
            log.info("Ward PQ self-heal: sent empty key-exchange to %s/%d", sender, sender_sid)
        except Exception as e:
            log.info("Ward PQ self-heal failed for %s/%d: %s", sender, sender_sid, e)
            self._record_error("self-heal", "%s/%d" % (sender, sender_sid), str(e), aid)

    async def _maybe_refill_prekeys(self, session) -> None:
        aid = session.account.id
        if not self.available or aid not in self._identities:
            return
        thresh = int(self.core.settings["advanced.prekey_threshold"] or 25)
        async with self._lock(aid):
            identity = self._identities[aid]
            rot = await aio.run_in_thread(
                ffi.rotate_prekeys,
                identity, session.jid,
                thresh, DEFAULT_OPKS, thresh, DEFAULT_PQOPKS,
                False, False,
            )
            if rot.get("changed"):
                self._identities[aid] = rot["identity_state"]
                self._own_bundles[aid] = rot["bundle"]
                await self._storage(aid).save_identity(rot["identity_state"])
                bundle = rot["bundle"]
            else:
                bundle = await aio.run_in_thread(ffi.export_bundle, identity, session.jid)
                self._own_bundles[aid] = bundle
        if session.online:
            with contextlib.suppress(Exception):
                await Pep.publish(
                    session,
                    pq_stanzas.NS_PQ_BUNDLES + str(int(bundle["device_id"])),
                    pq_stanzas.build_bundle(bundle),
                    "current",
                    {**OPEN, "pubsub#max_items": "1"},
                )

    @staticmethod
    def _apply_content(inc: Incoming, inner: ET.Element, content: list[ET.Element]) -> None:
        outer_markdown = inc.pm.markdown
        new = ET.Element(inner.tag, dict(inner.attrib))
        drop = {
            "{%s}encrypted" % pq_stanzas.NS_PQ,
            "{%s}body" % core_stanzas.NS_CLIENT,
            "{%s}encryption" % core_stanzas.NS_EME,
        } | core_stanzas.SCE_CONTENT
        for child in inner:
            if child.tag not in drop:
                new.append(child)
        for c in content:
            new.append(c)
        pm = core_stanzas.parse(new)
        pm.markdown = pm.markdown or outer_markdown
        pm.wrapper = inc.pm.wrapper
        pm.stanza_ids = inc.pm.stanza_ids or pm.stanza_ids
        pm.delay = inc.pm.delay or pm.delay
        inc.pm = pm
