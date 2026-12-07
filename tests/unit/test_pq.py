"""Unit tests for Ward PQ (PQXDH + SPQR, urn:ward:pq:0) Python + XMPP + SQLite + E2E integration."""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock
from xml.etree import ElementTree as ET

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ward import deps, paths, schema
from ward.core import stanzas as core_stanzas
from ward.core import uri
from ward.core.chat import EncryptionBlocked, Incoming, OnlyThisDevice
from ward.core.e2e import E2E
from ward.core.models import AccountItem, ChatItem
from ward.core.omemo import sce
from ward.core.pq import ffi, stanzas as pq_stanzas
from ward.core.pq.service import PqService
from ward.core.pq.storage import BLIND, DISTRUSTED, TRUSTED, UNDECIDED, VERIFIED, PqStorage
from ward.core.storage import db as dbmod
from ward.core.storage.db import Database
from ward.settings import Settings


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _fake_fp(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _sample_bundle(device_id: int = 101, fp: str | None = None) -> dict:
    return {
        "device_id": device_id,
        "ik_ed": _b64(b"ik-ed-%d" % device_id),
        "ik_x": _b64(b"ik-x-%d" % device_id),
        "ik_bind_sig": _b64(b"bind-sig-%d" % device_id),
        "fingerprint": fp or _fake_fp("dev-%d" % device_id),
        "spk_id": 1,
        "spk": _b64(b"spk-1"),
        "spks": _b64(b"spks-1"),
        "pqspk_id": 1,
        "pqspk": _b64(b"pqspk-1" * 10),
        "pqspks": _b64(b"pqspks-1"),
        "opks": [{"id": 1, "pk": _b64(b"opk-1")}, {"id": 2, "pk": _b64(b"opk-2")}],
        "pqopks": [
            {"id": 10, "ek": _b64(b"pqopk-10" * 10), "sig": _b64(b"pqopk-sig-10")},
            {"id": 11, "ek": _b64(b"pqopk-11" * 10), "sig": _b64(b"pqopk-sig-11")},
        ],
    }


class TestPqFfi(unittest.TestCase):
    def tearDown(self):
        ffi.reset_cache()

    def test_search_order_and_unavailable_graceful(self):
        with mock.patch.dict(os.environ, {"WARD_PQ_LIB": "/tmp/does-not-exist-ward-pq.so"}, clear=False):
            ffi.reset_cache()
            cands = ffi.candidate_paths()
            self.assertEqual(cands[0], "/tmp/does-not-exist-ward-pq.so")
            self.assertTrue(cands[1].endswith(os.path.join("ward", "core", "pq", ffi.lib_filename())))
            self.assertIn(os.path.join("rust", "ward_pq", "target", "release", ffi.lib_filename()), cands[2])
            self.assertIn(os.path.join("rust", "ward_pq", "target", "debug", ffi.lib_filename()), cands[3])
            with mock.patch.object(ffi, "candidate_paths", return_value=["/tmp/nonexistent-ward-pq-123.so"]):
                ffi.reset_cache()
                self.assertFalse(ffi.available())
                self.assertIn("not found", ffi.load_error())
                with self.assertRaises(ffi.LoadError):
                    ffi.load()

    def test_abi_mismatch_raises_load_error(self):
        fake_lib = mock.MagicMock()
        fake_lib.ward_pq_abi_version.return_value = 99
        with mock.patch.object(ffi, "candidate_paths", return_value=["libward_pq.so"]), \
                mock.patch.object(ctypes, "CDLL", return_value=fake_lib):
            ffi.reset_cache()
            self.assertFalse(ffi.available())
            self.assertIn("ABI mismatch", ffi.load_error())

    def test_wrappers_and_error_envelope(self):
        class FakeLib:
            def __init__(self):
                self._ptrs = {}
                self._seq = 0
                self.freed = []
                self.ward_pq_abi_version = mock.MagicMock(return_value=ffi.ABI_VERSION)
                self.ward_pq_version = mock.MagicMock(return_value=b"0.1.0")
                self.ward_pq_free_str = mock.MagicMock(side_effect=self._free)
                self.ward_pq_fingerprint = mock.MagicMock(side_effect=self._fp)
                self.ward_pq_init_identity = mock.MagicMock(side_effect=self._init_id)
                self.ward_pq_rotate_prekeys = mock.MagicMock(side_effect=self._rot)
                self.ward_pq_export_bundle = mock.MagicMock(side_effect=self._exp)
                self.ward_pq_verify_bundle = mock.MagicMock(side_effect=self._ver)
                self.ward_pq_init_session = mock.MagicMock(side_effect=self._init_sess)
                self.ward_pq_encrypt = mock.MagicMock(side_effect=self._enc)
                self.ward_pq_decrypt = mock.MagicMock(side_effect=self._dec)

            def _alloc(self, obj):
                self._seq += 1
                buf = ctypes.create_string_buffer(json.dumps(obj).encode("utf-8"))
                ptr = ctypes.addressof(buf)
                self._ptrs[ptr] = buf
                return ptr

            def _free(self, ptr):
                self.freed.append(ptr)
                self._ptrs.pop(ptr, None)

            def _fp(self, _ed, _x):
                return self._alloc({"ok": True, "data": {"fingerprint": "a" * 64}})

            def _init_id(self, dev_id, _jid, _n1, _n2):
                b = _sample_bundle(dev_id)
                return self._alloc({"ok": True, "data": {"identity_state": {"device_id": dev_id}, "bundle": b}})

            def _rot(self, _id, _jid, *_a):
                return self._alloc({"ok": True, "data": {
                    "identity_state": {"device_id": 7}, "bundle": _sample_bundle(7), "changed": True}})

            def _exp(self, _id, _jid):
                return self._alloc({"ok": True, "data": {"bundle": _sample_bundle(7)}})

            def _ver(self, _own, _peer, _dev, _b):
                return self._alloc({"ok": False, "error": "bad signature"})

            def _init_sess(self, _id, _own, _peer, _dev, _b):
                return self._alloc({"ok": True, "data": {"session_state": {"s": 1}, "peer_fingerprint": "b" * 64}})

            def _enc(self, _id, _smap, _own, _pt, _targets):
                return self._alloc({"ok": True, "data": {
                    "payload_b64": None,
                    "envelopes": [{"jid": "bob@x", "device_id": 2, "kex": "pqxdh", "envelope_b64": "ZW52"}],
                    "updated_sessions": {"bob@x:2": {"s": 2}},
                }})

            def _dec(self, _id, _sess, _own, _snd, _dev, _kex, _env, _pl):
                return self._alloc({"ok": True, "data": {
                    "plaintext_b64": None,
                    "identity_state": {"device_id": 7},
                    "session_state": {"s": 3},
                    "sender_fingerprint": "c" * 64,
                    "pqxdh_used": True,
                    "spqr_ratchet_used": False,
                    "consumed_opk_id": 1,
                    "consumed_pqopk_id": 10,
                }})

        fake = FakeLib()
        with mock.patch.object(ffi, "load", return_value=fake):
            self.assertEqual(ffi.ward_pq_abi_version(), 1)
            self.assertEqual(ffi.ward_pq_version(), "0.1.0")
            self.assertEqual(ffi.fingerprint("ed", "x"), "a" * 64)
            init = ffi.init_identity(7, "alice@x", 50, 50)
            self.assertEqual(init["bundle"]["device_id"], 7)
            self.assertTrue(ffi.rotate_prekeys(init["identity_state"], "alice@x")["changed"])
            self.assertEqual(ffi.export_bundle(init["identity_state"], "alice@x")["device_id"], 7)
            with self.assertRaises(ffi.FfiError):
                ffi.verify_bundle("alice@x", "bob@x", 2, _sample_bundle(2))
            sess = ffi.init_session(init["identity_state"], "alice@x", "bob@x", 2, _sample_bundle(2))
            self.assertEqual(sess["peer_fingerprint"], "b" * 64)
            enc = ffi.encrypt(init["identity_state"], {}, "alice@x", "", [{"jid": "bob@x", "device_id": 2}])
            self.assertIsNone(enc["payload_b64"])
            dec = ffi.decrypt(init["identity_state"], None, "alice@x", "bob@x", 2, "pqxdh", "ZW52", None)
            self.assertIsNone(dec["plaintext_b64"])
            self.assertEqual(len(fake.freed), 8)
            self.assertEqual(fake._ptrs, {})


class TestPqStanzasAndUri(unittest.TestCase):
    def test_device_list_roundtrip(self):
        el = pq_stanzas.build_device_list({101: "Ward Linux", 202: ""})
        self.assertEqual(el.tag, "{urn:ward:pq:0}devices")
        parsed = pq_stanzas.parse_device_list(el)
        self.assertEqual(parsed, {101: "Ward Linux", 202: ""})

    def test_bundle_roundtrip(self):
        bundle = _sample_bundle(42)
        el = pq_stanzas.build_bundle(bundle)
        self.assertEqual(el.tag, "{urn:ward:pq:0}bundle")
        parsed = pq_stanzas.parse_bundle(el, device_id=42)
        self.assertEqual(parsed["device_id"], 42)
        self.assertEqual(parsed["ik_ed"], bundle["ik_ed"])
        self.assertEqual(parsed["ik_x"], bundle["ik_x"])
        self.assertEqual(parsed["ik_bind_sig"], bundle["ik_bind_sig"])
        self.assertEqual(parsed["spk_id"], 1)
        self.assertEqual(parsed["pqspk_id"], 1)
        self.assertEqual(parsed["opks"], bundle["opks"])
        self.assertEqual(parsed["pqopks"], bundle["pqopks"])

    def test_encrypted_message_roundtrip_and_stanza_parse(self):
        envelopes = [
            {"jid": "bob@example.org", "device_id": 22, "kex": "pqxdh", "envelope_b64": "ZW52MQ=="},
            {"jid": "alice@example.org", "device_id": 11, "kex": "dr", "envelope_b64": "ZW52Mg=="},
        ]
        enc_el = pq_stanzas.build_encrypted(10, envelopes, "cGF5bG9hZA==")
        parsed_pq = pq_stanzas.parse_encrypted(enc_el)
        self.assertEqual(parsed_pq.sid, 10)
        self.assertEqual(parsed_pq.payload_b64, "cGF5bG9hZA==")
        self.assertFalse(pq_stanzas.is_key_exchange(enc_el))
        self.assertEqual(parsed_pq.find_key("bob@example.org/phone", 22).kex, "pqxdh")
        self.assertEqual(parsed_pq.find_key("alice@example.org", 11).kex, "dr")
        self.assertIsNone(parsed_pq.find_key("carol@example.org", 99))

        msg = ET.Element("{jabber:client}message", {"type": "chat", "from": "alice@example.org/a",
                                                     "to": "bob@example.org", "id": "m1"})
        msg.append(enc_el)
        pq_stanzas.add_eme(msg)
        pm = core_stanzas.parse(msg)
        self.assertTrue(pm.encrypted)
        self.assertIsNotNone(pm.pq)
        self.assertEqual(pm.eme, "urn:ward:pq:0")

    def test_key_exchange_without_payload(self):
        enc_el = pq_stanzas.build_encrypted(
            10, [{"jid": "bob@example.org", "device_id": 22, "kex": "pqxdh", "envelope_b64": "ZW52"}], None
        )
        self.assertIsNone(enc_el.find("{urn:ward:pq:0}payload"))
        self.assertTrue(pq_stanzas.is_key_exchange(enc_el))
        parsed = pq_stanzas.parse_encrypted(enc_el)
        self.assertIsNone(parsed.payload_b64)

    def test_xmpp_uri_pq_roundtrip(self):
        fp1 = "a" * 64
        fp2 = "b" * 64
        built = uri.build_xmpp("alice@example.org", omemo={5: fp1}, pq={7: fp2})
        parsed = uri.parse_xmpp(built)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.omemo, {5: fp1})
        self.assertEqual(parsed.pq, {7: fp2})


class TestPqStorageAndMigration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(os.environ, {"WARD_HOME": self._tmp.name, "WARD_SECRETS": "memory"})
        self._env.start()
        self.db = Database(paths.db_file())
        self.db.open()
        self.acc_id = await self.db.insert("accounts", {"jid": "alice@example.org", "created_at": 1})

    async def asyncTearDown(self):
        self.db.close()
        self._env.stop()
        self._tmp.cleanup()

    async def test_migration_creates_pq_tables_and_keeps_omemo(self):
        v = self.db.run_sync(lambda c: c.execute("SELECT MAX(version) FROM schema_version").fetchone()[0])
        self.assertEqual(v, dbmod.latest_version())
        self.assertGreaterEqual(v, 4)
        tables = self.db.run_sync(lambda c: {r[0] for r in c.execute("SELECT name FROM sqlite_master")})
        for t in ("omemo_store", "omemo_devices", "pgp_keys", "pq_store", "pq_devices"):
            self.assertIn(t, tables)

    async def test_storage_crud(self):
        st = PqStorage(self.db, self.acc_id)
        await st.save_identity({"device_id": 101})
        self.assertEqual(await st.load_identity(), {"device_id": 101})

        await st.save_session("Bob@Example.org/phone", 202, {"chain": 1})
        self.assertEqual(await st.load_session("bob@example.org", 202), {"chain": 1})
        smap = await st.load_sessions_for([("bob@example.org", 202), ("carol@example.org", 303)])
        self.assertEqual(smap, {"bob@example.org:202": {"chain": 1}})

        await st.sync_active_devices("bob@example.org", {202: "Phone", 203: "Laptop"}, 1000)
        await st.upsert_device("bob@example.org", 202, fingerprint="f" * 64)
        await st.set_trust("bob@example.org", 202, VERIFIED, verified_at=2000)
        dev = await st.get_device("bob@example.org", 202)
        self.assertEqual(dev["trust"], VERIFIED)
        self.assertEqual(dev["fingerprint"], "f" * 64)
        self.assertEqual(dev["verified_at"], 2000)

        await st.sync_active_devices("bob@example.org", {202: "Phone"}, 3000)
        dev203 = await st.get_device("bob@example.org", 203)
        self.assertEqual(dev203["active"], 0)

        removed = await st.forget_contact("bob@example.org")
        self.assertGreaterEqual(removed, 3)
        self.assertEqual(await st.list_devices("bob@example.org"), [])
        self.assertIsNone(await st.load_session("bob@example.org", 202))


class _FakeCore:
    """Minimal Core double for PqService + E2E unit tests."""

    def __init__(self, db: Database, settings: Settings):
        from ward.core.pep import Pep

        self.db = db
        self.settings = settings
        self.pep = Pep(self)
        self.accounts_map: dict[int, AccountItem] = {}
        self.chats_list: list[ChatItem] = []
        self.omemo = None
        self.pgp = None
        self.muc = SimpleNamespace(encryption_recipients=lambda chat: set(), room=lambda aid, jid: None)
        self.pq = PqService(self)
        self.e2e = E2E(self)

        class _Accounts:
            def __init__(self, m):
                self._m = m

            def get(self, aid):
                return self._m.get(aid)

            def list(self):
                return list(self._m.values())

        class _Chats:
            def __init__(self, lst):
                self._lst = lst

            def find(self, aid, jid, ctype="chat"):
                for c in self._lst:
                    if c.account_id == aid and c.jid == jid and c.type == ctype:
                        return c
                return None

            def for_account(self, aid):
                return [c for c in self._lst if c.account_id == aid]

        self.accounts = _Accounts(self.accounts_map)
        self.chats = _Chats(self.chats_list)


class _FakeSession:
    def __init__(self, acc: AccountItem, pep_store: dict):
        self.account = acc
        self.jid = acc.jid
        self.online = True
        self.features: list[str] = []
        self.sent: list[ET.Element] = []
        self._pep_store = pep_store
        self._signals: dict[str, list] = {}

    def add_feature(self, feat: str) -> None:
        self.features.append(feat)

    def connect(self, sig: str, cb) -> int:
        self._signals.setdefault(sig, []).append(cb)
        return len(self._signals[sig])

    def new_message(self, to: str, mtype: str = "chat", mid: str = "m1") -> ET.Element:
        return ET.Element("{jabber:client}message", {"to": to, "type": mtype, "id": mid})

    def send(self, el: ET.Element) -> None:
        self.sent.append(el)

    async def iq(self, kind: str, to: str | None, payload: ET.Element) -> ET.Element:
        target = (to or self.jid).split("/")[0].lower()
        res = ET.Element("{jabber:client}iq", {"type": "result"})
        if kind == "set":
            pub = payload.find("{http://jabber.org/protocol/pubsub}publish")
            if pub is not None:
                node = pub.get("node", "")
                item = pub.find("{http://jabber.org/protocol/pubsub}item")
                if item is not None and len(item):
                    self._pep_store[(target, node)] = item[0]
            del_el = payload.find("{http://jabber.org/protocol/pubsub#owner}delete")
            if del_el is not None:
                self._pep_store.pop((target, del_el.get("node", "")), None)
            return res
        items_q = payload.find("{http://jabber.org/protocol/pubsub}items")
        if items_q is not None:
            node = items_q.get("node", "")
            stored = self._pep_store.get((target, node))
            ps = ET.SubElement(res, "{http://jabber.org/protocol/pubsub}pubsub")
            its = ET.SubElement(ps, "{http://jabber.org/protocol/pubsub}items", {"node": node})
            if stored is not None:
                it = ET.SubElement(its, "{http://jabber.org/protocol/pubsub}item", {"id": "current"})
                it.append(stored)
        return res


def _mock_crypto_module():
    """Stateful deterministic pure-Python FFI double simulating libward_pq for service tests."""
    identities: dict[str, dict] = {}

    def init_identity(dev_id, own_jid, num_opks=100, num_pqopks=100):
        fp = _fake_fp("%s:%d" % (own_jid, dev_id))
        state = {"device_id": dev_id, "own_jid": own_jid, "fingerprint": fp, "opk_count": num_opks}
        identities["%s:%d" % (own_jid, dev_id)] = state
        return {"identity_state": state, "bundle": _sample_bundle(dev_id, fp)}

    def rotate_prekeys(identity_state, own_jid, min_opks=25, target_opks=100, min_pqopks=25,
                       target_pqopks=100, rotate_spk=False, rotate_pqspk=False):
        changed = rotate_spk or rotate_pqspk or identity_state.get("opk_count", 100) < min_opks
        new_state = dict(identity_state)
        if changed:
            new_state["opk_count"] = target_opks
        return {
            "identity_state": new_state,
            "bundle": _sample_bundle(new_state["device_id"], new_state["fingerprint"]),
            "changed": changed,
        }

    def export_bundle(identity_state, own_jid):
        return _sample_bundle(identity_state["device_id"], identity_state["fingerprint"])

    def verify_bundle(own_jid, peer_jid, peer_device_id, bundle):
        if bundle.get("ik_bind_sig") == "BAD":
            return {"valid": False, "fingerprint": None, "reason": "bad signature"}
        return {"valid": True, "fingerprint": bundle.get("fingerprint") or _fake_fp("%s:%d" % (peer_jid, peer_device_id)), "reason": None}

    def init_session(identity_state, own_jid, peer_jid, peer_device_id, peer_bundle):
        return {
            "session_state": {"peer": peer_jid, "peer_dev": peer_device_id, "step": 0, "established": True},
            "peer_fingerprint": peer_bundle.get("fingerprint") or _fake_fp("%s:%d" % (peer_jid, peer_device_id)),
        }

    def encrypt(identity_state, sessions_map, own_jid, plaintext_b64, targets):
        updated = {}
        envelopes = []
        payload_b64 = plaintext_b64 if plaintext_b64 else None
        for t in targets:
            key = "%s:%d" % (t["jid"], t["device_id"])
            s = dict(sessions_map[key])
            kex = "pqxdh" if s["step"] == 0 else "dr"
            s["step"] += 1
            updated[key] = s
            env = json.dumps({"from_dev": identity_state["device_id"], "to": key, "step": s["step"]}).encode("utf-8")
            envelopes.append({"jid": t["jid"], "device_id": t["device_id"], "kex": kex, "envelope_b64": _b64(env)})
        return {"payload_b64": payload_b64, "envelopes": envelopes, "updated_sessions": updated}

    def decrypt(identity_state, session_state, own_jid, sender_jid, sender_device_id, kex, envelope_b64, payload_b64):
        new_ident = dict(identity_state)
        consumed_opk = None
        consumed_pqopk = None
        if kex == "pqxdh":
            new_ident["opk_count"] = max(0, new_ident.get("opk_count", 100) - 80)
            consumed_opk = 1
            consumed_pqopk = 10
        new_sess = dict(session_state or {"peer": sender_jid, "peer_dev": sender_device_id, "step": 0})
        new_sess["step"] += 1
        return {
            "plaintext_b64": payload_b64,
            "identity_state": new_ident,
            "session_state": new_sess,
            "sender_fingerprint": _fake_fp("%s:%d" % (sender_jid, sender_device_id)),
            "pqxdh_used": kex == "pqxdh",
            "spqr_ratchet_used": False,
            "consumed_opk_id": consumed_opk,
            "consumed_pqopk_id": consumed_pqopk,
        }

    return {
        "available": lambda: True,
        "init_identity": init_identity,
        "rotate_prekeys": rotate_prekeys,
        "export_bundle": export_bundle,
        "verify_bundle": verify_bundle,
        "init_session": init_session,
        "encrypt": encrypt,
        "decrypt": decrypt,
    }


class TestPqServiceAndE2E(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(os.environ, {"WARD_HOME": self._tmp.name, "WARD_SECRETS": "memory"})
        self._env.start()
        self.db = Database(paths.db_file())
        self.db.open()
        self.settings = Settings()
        self.pep_store: dict = {}

        aid_a = await self.db.insert("accounts", {"jid": "alice@example.org", "created_at": 1})
        aid_b = await self.db.insert("accounts", {"jid": "bob@example.org", "created_at": 1})
        self.acc_a = AccountItem(id=aid_a, jid="alice@example.org")
        self.acc_b = AccountItem(id=aid_b, jid="bob@example.org")
        self.core = _FakeCore(self.db, self.settings)
        self.core.accounts_map[aid_a] = self.acc_a
        self.core.accounts_map[aid_b] = self.acc_b
        self.sess_a = _FakeSession(self.acc_a, self.pep_store)
        self.sess_b = _FakeSession(self.acc_b, self.pep_store)

        self._patches = []
        mocks = _mock_crypto_module()
        for name, fn in mocks.items():
            p = mock.patch.object(ffi, name, side_effect=fn)
            p.start()
            self._patches.append(p)

    async def asyncTearDown(self):
        for p in self._patches:
            p.stop()
        self.core.pq.shutdown()
        self.db.close()
        self._env.stop()
        self._tmp.cleanup()

    async def test_online_encrypt_decrypt_trust_and_key_exchange(self):
        self.core.pq.attach(self.sess_a)
        self.core.pq.attach(self.sess_b)
        self.assertIn(pq_stanzas.NS_PQ_DEVICES + "+notify", self.sess_a.features)

        await self.core.pq.on_online(self.sess_a, False)
        await self.core.pq.on_online(self.sess_b, False)

        dev_a, fp_a = await self.core.pq.own_fingerprint(self.sess_a)
        dev_b, fp_b = await self.core.pq.own_fingerprint(self.sess_b)
        self.assertEqual(len(fp_a), 64)
        self.assertEqual(len(fp_b), 64)

        chat_ab = ChatItem(id=1, account_id=self.acc_a.id, jid="bob@example.org", type="chat", encryption="default")
        self.core.chats_list.append(chat_ab)

        # Before Alice learns Bob's devices, PQ-first default tries PQ first
        self.assertEqual(self.core.e2e.method(chat_ab), "pq")

        # Manual trust mode so we can verify undecided -> banner -> verified transition
        self.settings.set("encryption.trust", "manual")
        await self.core.pq.refresh_devices(self.sess_a, "bob@example.org", force=True)
        # Now peer advertises urn:ward:pq:0:devices -> E2E default prefers PQ automatically
        self.assertEqual(self.core.e2e.method(chat_ab), "pq")
        self.assertEqual(chat_ab.new_devices, 1)
        state, _reason = self.core.e2e.describe(chat_ab)
        self.assertEqual(state, "blocked")

        # Sending while Bob's device is undecided must block
        msg_el = ET.Element("{jabber:client}message", {"to": "bob@example.org", "type": "chat", "id": "m1"})
        ET.SubElement(msg_el, "{jabber:client}body").text = "hello pq"
        with self.assertRaises(EncryptionBlocked):
            await self.core.e2e.encrypt(self.sess_a, chat_ab, msg_el)

        # Trust Bob's device -> banner clears, chat becomes ready
        await self.core.pq.trust_device(self.sess_a, "bob@example.org", dev_b, VERIFIED)
        self.assertEqual(chat_ab.new_devices, 0)
        state, _reason = self.core.e2e.describe(chat_ab)
        self.assertEqual(state, "pq")

        # Encrypt via E2E
        out_el, enc_used = await self.core.e2e.encrypt(self.sess_a, chat_ab, msg_el)
        self.assertEqual(enc_used, "pq")
        pm_wire = core_stanzas.parse(out_el)
        self.assertTrue(pm_wire.encrypted)
        self.assertIsNotNone(pm_wire.pq)
        self.assertEqual(pm_wire.eme, "urn:ward:pq:0")
        self.assertEqual(pm_wire.body, pq_stanzas.FALLBACK_BODY)

        # Bob receives and decrypts via E2E
        out_el.set("from", "alice@example.org/ward")
        await self.core.pq.trust_device(self.sess_b, "alice@example.org", dev_a, TRUSTED)
        inc = Incoming(core_stanzas.parse(out_el), outgoing=False, peer="alice@example.org", when=1000)
        await self.core.e2e.decrypt(self.sess_b, out_el, inc)
        self.assertEqual(inc.decrypt_error, "")
        self.assertEqual(inc.encryption, "pq")
        self.assertEqual(inc.sender_device, dev_a)
        self.assertEqual(inc.pm.body, "hello pq")

        # Empty key-exchange message roundtrip (payload_b64 is None)
        await self.core.pq.send_key_exchange(self.sess_a, "bob@example.org", dev_b)
        self.assertEqual(len(self.sess_a.sent), 1)
        kex_el = self.sess_a.sent[0]
        kex_el.set("from", "alice@example.org/ward")
        kex_pm = core_stanzas.parse(kex_el)
        self.assertTrue(pq_stanzas.is_key_exchange(kex_pm.pq))
        inc_kex = Incoming(kex_pm, outgoing=False, peer="alice@example.org", when=2000)
        await self.core.e2e.decrypt(self.sess_b, kex_el, inc_kex)
        self.assertEqual(inc_kex.decrypt_error, "")
        self.assertIsNone(inc_kex.pm.body)

        # Distrusted device message is rejected
        await self.core.pq.trust_device(self.sess_b, "alice@example.org", dev_a, DISTRUSTED)
        inc_bad = Incoming(core_stanzas.parse(out_el), outgoing=False, peer="alice@example.org", when=3000)
        await self.core.e2e.decrypt(self.sess_b, out_el, inc_bad)
        self.assertIn("distrusted", inc_bad.decrypt_error.lower())

    async def test_policy_variants_and_backups(self):
        await self.core.pq.on_online(self.sess_a, False)
        await self.core.pq.on_online(self.sess_b, False)

        # Explicit per-chat pq
        c_pq = ChatItem(id=10, account_id=self.acc_a.id, jid="stranger@example.org", type="chat", encryption="pq")
        self.assertEqual(self.core.e2e.policy(c_pq), "always")
        self.assertEqual(self.core.e2e.method(c_pq), "pq")

        # Explicit per-account pq, overridden by per-chat omemo2 / off
        self.acc_a.options["encryption"] = "pq"
        c_def = ChatItem(id=11, account_id=self.acc_a.id, jid="other@example.org", type="chat", encryption="default")
        c_om2 = ChatItem(id=12, account_id=self.acc_a.id, jid="other@example.org", type="chat", encryption="omemo2")
        c_off = ChatItem(id=13, account_id=self.acc_a.id, jid="other@example.org", type="chat", encryption="off")
        self.assertEqual(self.core.e2e.method(c_def), "pq")
        self.assertEqual(self.core.e2e.method(c_om2), "omemo")
        self.assertEqual(self.core.e2e.method(c_off), "none")

        # Note-to-self with only this device raises OnlyThisDevice
        c_self = ChatItem(id=14, account_id=self.acc_a.id, jid=self.acc_a.jid, type="chat", encryption="pq")
        el = ET.Element("{jabber:client}message", {"to": self.acc_a.jid, "type": "chat", "id": "self1"})
        ET.SubElement(el, "{jabber:client}body").text = "note"
        with self.assertRaises(OnlyThisDevice):
            await self.core.pq.encrypt(self.sess_a, c_self, el)

        # Trust export/import & device export/import & reset/forget
        await self.core.pq.refresh_devices(self.sess_a, "bob@example.org", force=True)
        dev_b, _ = await self.core.pq.own_fingerprint(self.sess_b)
        await self.core.pq.trust_device(self.sess_a, "bob@example.org", dev_b, VERIFIED)
        trust_blob = await self.core.pq.export_trust("pw123")
        dev_blob = await self.core.pq.export_device(self.sess_a, "pw123")
        await self.core.pq.forget_contact(self.sess_a, "bob@example.org")
        self.assertEqual(await self.core.pq.list_devices(self.sess_a, "bob@example.org", refresh=False), [])

        await self.core.pq.reset_identity(self.sess_a)
        await self.core.pq.import_device(self.sess_a, dev_blob, "pw123")
        await self.core.pq.refresh_devices(self.sess_a, "bob@example.org", force=True)
        n = await self.core.pq.import_trust(trust_blob, "pw123")
        self.assertGreaterEqual(n, 0)


class TestDepsAndSchema(unittest.TestCase):
    def test_deps_and_schema_integrity(self):
        keys = {f.key for f in deps.features()}
        self.assertIn("pq", keys)
        for key, spec in schema.SPECS.items():
            self.assertEqual(schema.coerce(spec, spec.default), spec.default, key)
        for key, spec in schema.ACCOUNT_SPECS.items():
            self.assertEqual(schema.coerce(spec, spec.default), spec.default, key)
        self.assertEqual(schema.coerce(schema.ACCOUNT_SPECS["encryption"], "pq"), "pq")
        self.assertEqual(schema.SPECS["encryption.protocol"].default, "omemo-legacy")
        for proto in ("pq", "omemo2", "omemo-legacy"):
            self.assertEqual(schema.coerce(schema.SPECS["encryption.protocol"], proto), proto)
        pq_choice = dict(schema.ACCOUNT_SPECS["encryption"].choices)
        self.assertEqual(pq_choice["pq"], "PQ")


class TestPqDefaultsCascadeAndWarnings(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(os.environ, {"WARD_HOME": self._tmp.name, "WARD_SECRETS": "memory"})
        self._env.start()
        self.db = Database(paths.db_file())
        self.db.open()
        self.settings = Settings()
        self.pep_store: dict = {}

        aid_a = await self.db.insert("accounts", {"jid": "alice@example.org", "created_at": 1})
        self.acc_a = AccountItem(id=aid_a, jid="alice@example.org")
        self.core = _FakeCore(self.db, self.settings)
        self.core.accounts_map[aid_a] = self.acc_a
        self.sess_a = _FakeSession(self.acc_a, self.pep_store)

        self._patches = []
        mocks = _mock_crypto_module()
        for name, fn in mocks.items():
            p = mock.patch.object(ffi, name, side_effect=fn)
            p.start()
            self._patches.append(p)

    async def asyncTearDown(self):
        for p in self._patches:
            p.stop()
        self.core.pq.shutdown()
        self.db.close()
        self._env.stop()
        self._tmp.cleanup()

    async def test_e2e_cascade_and_no_silent_downgrade(self):
        from ward.core.pq.service import PqNoPeerDevices

        await self.core.pq.on_online(self.sess_a, False)
        chat = ChatItem(id=1, account_id=self.acc_a.id, jid="bob@example.org", type="chat", encryption="default")
        el = ET.Element("{jabber:client}message", {"to": "bob@example.org", "type": "chat", "id": "m1"})
        ET.SubElement(el, "{jabber:client}body").text = "hi"

        # Fake OMEMO service tracking calls and known peer devices
        class _FakeOmemo:
            available = True
            legacy_enabled = True

            def __init__(self):
                self._devices: dict = {}
                self.calls: list[str] = []

            def ready(self, _s):
                return True

            def has_peer_devices(self, aid, jid):
                return bool(self._devices.get((aid, jid)))

            async def encrypt(self, _s, _c, _el, force=""):
                self.calls.append(force)
                return _el, ("omemo" if force in ("omemo-legacy", "prefer-legacy") else "omemo2")

        omemo = _FakeOmemo()
        self.core.omemo = omemo

        # 1. Default settings use lowest compatible protocol ("omemo-legacy" -> force="prefer-legacy").
        out, used = await self.core.e2e.encrypt(self.sess_a, chat, el)
        self.assertEqual(used, "omemo")
        self.assertEqual(omemo.calls, ["prefer-legacy"])

        # 2. Under encryption.protocol="pq", peer with no PQ and no OMEMO tries PQ, falls back to OMEMO force="".
        omemo.calls.clear()
        self.settings.set("encryption.protocol", "pq")
        out, used = await self.core.e2e.encrypt(self.sess_a, chat, el)
        self.assertEqual(used, "omemo2")
        self.assertEqual(omemo.calls, [""])

        # 3. Once peer has known OMEMO devices and zero PQ devices, method() returns "omemo"
        omemo._devices[(self.acc_a.id, "bob@example.org")] = [SimpleNamespace(namespaces={"urn:xmpp:omemo:2"})]
        self.assertEqual(self.core.e2e.method(chat), "omemo")

        # 4. If peer advertises an UNTRUSTED/UNDECIDED PQ device under pq protocol, NO silent downgrade to OMEMO!
        self.settings.set("encryption.trust", "manual")
        self.pep_store[("bob@example.org", pq_stanzas.NS_PQ_DEVICES)] = pq_stanzas.build_device_list({77: "BobPhone"})
        self.pep_store[("bob@example.org", pq_stanzas.NS_PQ_BUNDLES + "77")] = pq_stanzas.build_bundle(_sample_bundle(77))
        await self.core.pq.refresh_devices(self.sess_a, "bob@example.org", force=True)
        self.assertEqual(self.core.e2e.method(chat), "pq")
        omemo.calls.clear()
        with self.assertRaises(EncryptionBlocked) as ctx:
            await self.core.e2e.encrypt(self.sess_a, chat, el)
        self.assertNotIsInstance(ctx.exception, PqNoPeerDevices)
        self.assertEqual(omemo.calls, [])

        # 5. Preference overrides: omemo2 uses force="", omemo-legacy default uses force="prefer-legacy"
        self.settings.set("encryption.protocol", "omemo2")
        self.assertEqual(self.core.e2e.method(chat), "omemo")
        _, used = await self.core.e2e.encrypt(self.sess_a, chat, el)
        self.assertEqual(omemo.calls[-1], "")
        self.assertEqual(used, "omemo2")

        self.settings.set("encryption.protocol", "omemo-legacy")
        _, used = await self.core.e2e.encrypt(self.sess_a, chat, el)
        self.assertEqual(omemo.calls[-1], "prefer-legacy")
        self.assertEqual(used, "omemo")

        # Explicit chat override "pq" uses PQ even when default is omemo-legacy
        chat_pq = ChatItem(id=4, account_id=self.acc_a.id, jid="bob@example.org", type="chat", encryption="pq")
        self.assertEqual(self.core.e2e.method(chat_pq), "pq")

        # Explicit chat override "omemo2" keeps force="omemo2"
        chat_om2 = ChatItem(id=2, account_id=self.acc_a.id, jid="bob@example.org", type="chat", encryption="omemo2")
        await self.core.e2e.encrypt(self.sess_a, chat_om2, el)
        self.assertEqual(omemo.calls[-1], "omemo2")

        # If OMEMO is unavailable while protocol is omemo2, method() falls back to "pq"
        self.core.omemo = None
        self.settings.set("encryption.protocol", "omemo2")
        self.assertEqual(self.core.e2e.method(chat), "pq")

    async def test_omemo_service_describe_and_has_peer_devices(self):
        import types

        stubs: dict = {}
        if not deps.omemo_available():
            omemo_mod = types.ModuleType("omemo")
            omemo_sm = types.ModuleType("omemo.session_manager")
            for name in ("MessageNotForUs", "NoEligibleDevices", "SenderDistrusted",
                         "SenderNotFound", "SessionManager", "StillUndecided", "TrustDecisionFailed"):
                setattr(omemo_sm, name, type(name, (Exception,), {}))
            omemo_types = types.ModuleType("omemo.types")
            omemo_types.TrustLevel = object
            omemo_storage = types.ModuleType("omemo.storage")
            for name in ("Just", "Maybe", "Nothing", "Storage"):
                setattr(omemo_storage, name, type(name, (), {}))
            twomemo_mod = types.ModuleType("twomemo")
            twomemo_mod.twomemo = SimpleNamespace(NAMESPACE="urn:xmpp:omemo:2")
            oldmemo_mod = types.ModuleType("oldmemo")
            oldmemo_mod.oldmemo = SimpleNamespace(NAMESPACE="eu.siacs.conversations.axolotl")
            stubs = {
                "omemo": omemo_mod,
                "omemo.session_manager": omemo_sm,
                "omemo.types": omemo_types,
                "omemo.storage": omemo_storage,
                "twomemo": twomemo_mod,
                "oldmemo": oldmemo_mod,
            }
        with mock.patch.dict(sys.modules, stubs):
            from ward.core.omemo.service import NS1, NS2, OmemoService

            omemo = OmemoService.__new__(OmemoService)
            omemo.core = SimpleNamespace(
                settings=self.settings,
                accounts=self.core.accounts,
            )
            omemo.managers = {self.acc_a.id: object()}
            omemo._devices = {}

            self.assertFalse(omemo.has_peer_devices(self.acc_a.id, "bob@example.org"))
            dev_om2 = SimpleNamespace(
                trust_level_name=TRUSTED,
                active=[(NS2, True)],
                namespaces={NS2},
            )
            omemo._devices[(self.acc_a.id, "bob@example.org")] = [dev_om2]
            self.assertTrue(omemo.has_peer_devices(self.acc_a.id, "bob@example.org"))

            chat = ChatItem(id=3, account_id=self.acc_a.id, jid="bob@example.org", type="chat", encryption="default")
            # Under pq or omemo2 default, describe prefers OMEMO 2 (forced="")
            self.settings.set("encryption.protocol", "pq")
            state, _ = omemo.describe(chat)
            self.assertEqual(state, "omemo")
            self.settings.set("encryption.protocol", "omemo2")
            state, _ = omemo.describe(chat)
            self.assertEqual(state, "omemo")

            # Under omemo-legacy default, describe gracefully upgrades to OMEMO 2 for OMEMO-2-only peer,
            # uses omemo-legacy when peer supports Legacy, and blocks when explicitly forced to omemo-legacy.
            self.settings.set("encryption.protocol", "omemo-legacy")
            with mock.patch.object(OmemoService, "legacy_enabled", new_callable=mock.PropertyMock, return_value=True):
                state, _ = omemo.describe(chat)
                self.assertEqual(state, "omemo")
                forced_chat = ChatItem(id=4, account_id=self.acc_a.id, jid="bob@example.org", type="chat", encryption="omemo-legacy")
                state, _ = omemo.describe(forced_chat)
                self.assertEqual(state, "blocked")
                dev_om1 = SimpleNamespace(trust_level_name=TRUSTED, active=[(NS1, True)], namespaces={NS1})
                omemo._devices[(self.acc_a.id, "bob@example.org")] = [dev_om1]
                state, _ = omemo.describe(chat)
                self.assertEqual(state, "omemo-legacy")

    async def test_requests_encryption_persistence_and_prequantum_signals(self):
        from ward.core.core import Core

        core = Core(settings=self.settings, db=self.db, connect=False)
        await core.accounts.load()
        await core.roster.contacts.load()
        await core.chats.load()
        await core.requests.load()
        try:
            events: list[tuple] = []
            core.connect("pre-quantum-chat", lambda _c, chat, jid, proto: events.append((chat, jid, proto)))

            # Requests.add_request persists encryption across reload
            req = await core.requests.add_request(self.acc_a, "stranger@example.org", "hi", "message", 42,
                                                 encryption="omemo2")
            self.assertEqual(req.encryption, "omemo2")
            await core.requests.load()
            reloaded = core.requests.find(self.acc_a.id, "stranger@example.org")
            self.assertIsNotNone(reloaded)
            self.assertEqual(reloaded.encryption, "omemo2")

            # PQ never triggers pre-quantum warning
            self.assertFalse(core.notify_pre_quantum(self.acc_a.id, "pqpeer@example.org", "pq"))
            self.assertEqual(events, [])

            # Incoming live message from stranger with omemo2 creates request with encryption and emits once
            msg_el = ET.Element("{jabber:client}message", {
                "from": "newpeer@example.org/res", "to": self.acc_a.jid, "type": "chat", "id": "m_new1",
            })
            ET.SubElement(msg_el, "{jabber:client}body").text = "hello"
            inc = Incoming(core_stanzas.parse(msg_el), outgoing=False, peer="newpeer@example.org/res", when=1000)
            inc.encryption = "omemo2"
            await core.messaging.handle(self.sess_a, inc, is_pm=False)

            req2 = core.requests.find(self.acc_a.id, "newpeer@example.org")
            self.assertIsNotNone(req2)
            self.assertEqual(req2.encryption, "omemo2")
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0][1:], ("newpeer@example.org", "omemo2"))

            # Repeat call deduplicates
            self.assertFalse(core.notify_pre_quantum(self.acc_a.id, "newpeer@example.org", "omemo2"))
            self.assertEqual(len(events), 1)

            # accept_request emits if not previously warned (e.g. after restart)
            core._prequantum_warned.clear()
            chat2 = core.chats.find(self.acc_a.id, "newpeer@example.org", "chat")
            chat2.options.pop("prequantum_warned", None)
            await core.accept_request(self.acc_a, "newpeer@example.org")
            self.assertEqual(len(events), 2)
            self.assertEqual(events[1][1:], ("newpeer@example.org", "omemo2"))

            # Subscription presence request from peer with OMEMO devices and no PQ devices
            core.omemo = SimpleNamespace(
                available=True,
                has_peer_devices=lambda aid, jid: jid == "subpeer@example.org",
                peer_protocol=lambda aid, jid: "omemo" if jid == "subpeer@example.org" else "",
                shutdown=lambda: None,
            )
            pres = ET.Element("{jabber:client}presence", {"from": "subpeer@example.org", "type": "subscribe"})
            await core.roster._on_subscription(self.sess_a, "subpeer@example.org", "subscribe", pres)
            req_sub = core.requests.find(self.acc_a.id, "subpeer@example.org")
            self.assertIsNotNone(req_sub)
            self.assertEqual(req_sub.encryption, "omemo")
            self.assertEqual(len(events), 3)
            self.assertEqual(events[2][1:], ("subpeer@example.org", "omemo"))
        finally:
            await core.shutdown()

    async def test_pq_repair_preserves_identity_clears_sessions_and_republishes(self):
        await self.core.pq.on_online(self.sess_a, False)
        dev_a, fp_a = await self.core.pq.own_fingerprint(self.sess_a)

        # Add a verified peer device and an active peer session
        st = PqStorage(self.db, self.acc_a.id)
        await st.upsert_device("bob@example.org", 202, fingerprint="b" * 64, trust=VERIFIED, active=True)
        await st.save_session("bob@example.org", 202, {"peer": "bob@example.org", "step": 5})
        self.assertEqual(await st.count_sessions(), 1)

        # Simulate missing PEP device list and bundle before repair
        self.pep_store.pop(("alice@example.org", pq_stanzas.NS_PQ_DEVICES), None)
        self.pep_store.pop(("alice@example.org", pq_stanzas.NS_PQ_BUNDLES + str(dev_a)), None)

        rot_calls: list[tuple] = []
        orig_rot = ffi.rotate_prekeys.side_effect

        def spy_rot(*args, **kwargs):
            rot_calls.append((args, kwargs))
            return orig_rot(*args, **kwargs)

        with mock.patch.object(ffi, "rotate_prekeys", side_effect=spy_rot):
            summary = await self.core.pq.repair(self.sess_a)

        self.assertIn(str(dev_a), summary)
        # Identity and device ID preserved
        dev_after, fp_after = await self.core.pq.own_fingerprint(self.sess_a)
        self.assertEqual(dev_after, dev_a)
        self.assertEqual(fp_after, fp_a)
        # Verified peer fingerprint preserved
        bob_dev = await st.get_device("bob@example.org", 202)
        self.assertIsNotNone(bob_dev)
        self.assertEqual(bob_dev["trust"], VERIFIED)
        self.assertEqual(bob_dev["fingerprint"], "b" * 64)
        # Peer PQ sessions cleared
        self.assertEqual(await st.count_sessions(), 0)
        # SPK/PQSPK rotated and OPKs/PQOPKs refilled to DEFAULT_OPKS / DEFAULT_PQOPKS
        self.assertEqual(len(rot_calls), 1)
        args = rot_calls[0][0]
        self.assertEqual(args[2:8], (100, 100, 100, 100, True, True))
        # Fresh bundle and device list republished to PEP
        self.assertIn(("alice@example.org", pq_stanzas.NS_PQ_DEVICES), self.pep_store)
        self.assertIn(("alice@example.org", pq_stanzas.NS_PQ_BUNDLES + str(dev_a)), self.pep_store)

    async def test_pq_diagnostics_and_e2e_report(self):
        await self.core.pq.on_online(self.sess_a, False)
        dev_a, _ = await self.core.pq.own_fingerprint(self.sess_a)
        st = PqStorage(self.db, self.acc_a.id)
        await st.save_session("bob@example.org", 202, {"peer": "bob@example.org", "step": 2})

        diag = await self.core.pq.diagnostics(self.sess_a)
        self.assertTrue(diag["available"])
        self.assertTrue(diag["ready"])
        self.assertEqual(diag["device_id"], dev_a)
        self.assertEqual(diag["opk_count"], 2)
        self.assertEqual(diag["pqopk_count"], 2)
        self.assertEqual(diag["session_count"], 1)
        self.assertIsNotNone(diag["last_spk_rotation_age_s"])
        self.assertTrue(diag["pep_checked"])
        self.assertTrue(diag["pep_listed"])
        self.assertTrue(diag["pep_bundle_present"])

        # Removing own device from PEP is detected by live PEP check
        self.pep_store.pop(("alice@example.org", pq_stanzas.NS_PQ_DEVICES), None)
        diag2 = await self.core.pq.diagnostics(self.sess_a)
        self.assertFalse(diag2["pep_listed"])

        # Error ring buffer caps at MAX_RECENT_ERRORS (20) and appears in diagnostics_report()
        for i in range(25):
            self.core.e2e.record_error("pq", "bob@example.org/202", "err-%d" % i, account_id=self.acc_a.id)
        errs = self.core.e2e.recent_errors(self.acc_a.id)
        self.assertEqual(len(errs), 20)
        self.assertEqual(errs[0]["detail"], "err-5")
        self.assertEqual(errs[-1]["detail"], "err-24")

        report = await self.core.e2e.diagnostics_report(self.sess_a)
        self.assertIn("Ward Encryption Diagnostics", report)
        self.assertIn("alice@example.org", report)
        self.assertIn("NO (missing!)", report)
        self.assertIn("err-24", report)

    async def test_pq_self_heal_rate_limited_and_skips_history_sync(self):
        import asyncio

        await self.core.pq.on_online(self.sess_a, False)
        dev_a, _ = await self.core.pq.own_fingerprint(self.sess_a)

        # Publish Bob's bundle so self-heal can force-refresh and send key-exchange
        bob_sid = 777
        self.pep_store[("bob@example.org", pq_stanzas.NS_PQ_DEVICES)] = pq_stanzas.build_device_list({bob_sid: "Bob"})
        self.pep_store[("bob@example.org", pq_stanzas.NS_PQ_BUNDLES + str(bob_sid))] = pq_stanzas.build_bundle(
            _sample_bundle(bob_sid)
        )
        st = PqStorage(self.db, self.acc_a.id)
        await st.upsert_device("bob@example.org", bob_sid, fingerprint=_fake_fp("bob@example.org:%d" % bob_sid),
                               trust=TRUSTED, active=True)
        await st.save_session("bob@example.org", bob_sid, {"peer": "bob@example.org", "step": 9})

        def _make_bad_msg(mid: str) -> ET.Element:
            msg = ET.Element("{jabber:client}message", {
                "type": "chat", "from": "bob@example.org/phone", "to": "alice@example.org", "id": mid,
            })
            enc = pq_stanzas.build_encrypted(
                bob_sid,
                [{"jid": "alice@example.org", "device_id": dev_a, "kex": "dr", "envelope_b64": _b64(b"corrupt")}],
                _b64(b"ciphertext"),
            )
            msg.append(enc)
            return msg

        with mock.patch.object(ffi, "decrypt", side_effect=ffi.FfiError("ratchet desync")):
            # 1. History sync (mode='catchup' or history_sync active) must NOT self-heal
            self.core.pq.history_sync(self.sess_a, True)
            el_hist = _make_bad_msg("m_hist")
            inc_hist = Incoming(core_stanzas.parse(el_hist), outgoing=False, peer="bob@example.org", when=1000,
                                mode="live")
            await self.core.pq.decrypt(self.sess_a, el_hist, inc_hist)
            await asyncio.sleep(0.05)
            self.assertEqual(len(self.sess_a.sent), 0)
            self.assertIsNotNone(await st.load_session("bob@example.org", bob_sid))
            self.core.pq.history_sync(self.sess_a, False)

            el_catchup = _make_bad_msg("m_catchup")
            inc_catchup = Incoming(core_stanzas.parse(el_catchup), outgoing=False, peer="bob@example.org", when=1001,
                                   mode="catchup")
            await self.core.pq.decrypt(self.sess_a, el_catchup, inc_catchup)
            await asyncio.sleep(0.05)
            self.assertEqual(len(self.sess_a.sent), 0)

            # 2. Live decrypt failure drops broken session, force-refreshes bundle, sends empty key-exchange
            el_live = _make_bad_msg("m_live1")
            inc_live = Incoming(core_stanzas.parse(el_live), outgoing=False, peer="bob@example.org", when=2000,
                                mode="live")
            await self.core.pq.decrypt(self.sess_a, el_live, inc_live)
            await asyncio.sleep(0.05)
            self.assertIn("ratchet desync", inc_live.decrypt_error)
            self.assertEqual(len(self.sess_a.sent), 1)
            kex_pm = core_stanzas.parse(self.sess_a.sent[0])
            self.assertIsNotNone(kex_pm.pq)
            self.assertTrue(pq_stanzas.is_key_exchange(kex_pm.pq))
            # New session established by send_key_exchange (step=1, not old step=9)
            healed_sess = await st.load_session("bob@example.org", bob_sid)
            self.assertIsNotNone(healed_sess)
            self.assertEqual(healed_sess["step"], 1)

            # 3. Second live decrypt failure within 5-min cooldown must NOT send another key-exchange
            el_live2 = _make_bad_msg("m_live2")
            inc_live2 = Incoming(core_stanzas.parse(el_live2), outgoing=False, peer="bob@example.org", when=2005,
                                 mode="live")
            await self.core.pq.decrypt(self.sess_a, el_live2, inc_live2)
            await asyncio.sleep(0.05)
            self.assertEqual(len(self.sess_a.sent), 1)

            # 4. Error was recorded in E2E error ring buffer
            errs = self.core.e2e.recent_errors(self.acc_a.id)
            self.assertTrue(any("ratchet desync" in e["detail"] for e in errs))

    async def test_omemo_diagnostics_and_rate_limited_self_heal(self):
        import asyncio
        import types

        stubs: dict = {}
        if not deps.omemo_available():
            omemo_mod = types.ModuleType("omemo")
            omemo_sm = types.ModuleType("omemo.session_manager")
            for name in ("MessageNotForUs", "NoEligibleDevices", "SenderDistrusted",
                         "SenderNotFound", "SessionManager", "StillUndecided", "TrustDecisionFailed"):
                setattr(omemo_sm, name, type(name, (Exception,), {}))
            omemo_types = types.ModuleType("omemo.types")
            omemo_types.TrustLevel = object
            omemo_storage = types.ModuleType("omemo.storage")
            for name in ("Just", "Maybe", "Nothing", "Storage"):
                setattr(omemo_storage, name, type(name, (), {}))
            twomemo_mod = types.ModuleType("twomemo")
            twomemo_mod.twomemo = SimpleNamespace(NAMESPACE="urn:xmpp:omemo:2")
            oldmemo_mod = types.ModuleType("oldmemo")
            oldmemo_mod.oldmemo = SimpleNamespace(NAMESPACE="eu.siacs.conversations.axolotl")
            stubs = {
                "omemo": omemo_mod,
                "omemo.session_manager": omemo_sm,
                "omemo.types": omemo_types,
                "omemo.storage": omemo_storage,
                "twomemo": twomemo_mod,
                "oldmemo": oldmemo_mod,
            }

        with mock.patch.dict(sys.modules, stubs):
            from ward.core.omemo.service import NS2, OmemoService

            replaced: list[tuple] = []

            class _FakeMgr:
                @staticmethod
                async def _download_device_list(ns, jid):
                    return {555: "Ward"} if ns == NS2 else {}

                async def get_own_device_information(self):
                    return (SimpleNamespace(device_id=555), [])

                async def replace_session(self, ns, bare_jid, device_id):
                    replaced.append((ns, bare_jid, device_id))

            omemo = OmemoService.__new__(OmemoService)
            omemo.core = self.core
            omemo.available = True
            omemo.managers = {self.acc_a.id: _FakeMgr()}
            omemo._devices = {}
            omemo._history_syncing = set()
            omemo._heal_cooldowns = {}
            omemo._refreshed = {}
            omemo._namespaces = {self.acc_a.id: [NS2]}

            await self.db.execute(
                "INSERT INTO omemo_store (account_id, key, value) VALUES (?, ?, ?)",
                (self.acc_a.id, "/urn:xmpp:omemo:2/bob@example.org/99/double_ratchet", "{}"),
            )

            diag = await omemo.diagnostics(self.sess_a)
            self.assertTrue(diag["available"])
            self.assertTrue(diag["ready"])
            self.assertEqual(diag["device_id"], 555)
            self.assertEqual(diag["session_count"], 1)
            self.assertTrue(diag["pep_checked"])
            self.assertTrue(diag["pep_omemo2_listed"])

            # Simulate live OMEMO 2 decrypt failure -> triggers rate-limited self-heal once
            msg = ET.Element("{jabber:client}message", {
                "type": "chat", "from": "bob@example.org/phone", "to": "alice@example.org", "id": "om1",
            })
            enc = ET.SubElement(msg, "{%s}encrypted" % NS2)
            ET.SubElement(enc, "{%s}header" % NS2, {"sid": "99"})
            pm = core_stanzas.parse(msg)
            inc = Incoming(pm, outgoing=False, peer="bob@example.org", when=1000, mode="live")

            with mock.patch.object(omemo, "refresh", new=mock.AsyncMock()):
                omemo._maybe_schedule_self_heal(self.sess_a, omemo.managers[self.acc_a.id], pm, "bob@example.org", inc)
                await asyncio.sleep(0.05)
                self.assertEqual(replaced, [(NS2, "bob@example.org", 99)])

                # Second call within cooldown is skipped
                omemo._maybe_schedule_self_heal(self.sess_a, omemo.managers[self.acc_a.id], pm, "bob@example.org", inc)
                await asyncio.sleep(0.05)
                self.assertEqual(len(replaced), 1)

                # History sync mode is skipped even for a new sender device
                inc_hist = Incoming(pm, outgoing=False, peer="bob@example.org", when=1001, mode="catchup")
                omemo._heal_cooldowns.clear()
                omemo._maybe_schedule_self_heal(
                    self.sess_a, omemo.managers[self.acc_a.id], pm, "bob@example.org", inc_hist
                )
                await asyncio.sleep(0.05)
                self.assertEqual(len(replaced), 1)


@unittest.skipUnless(ffi.available(), "libward_pq shared library not built yet")
class TestPqLiveFfi(unittest.TestCase):
    def test_live_ffi_pqxdh_spqr_roundtrip(self):
        alice = ffi.init_identity(1, "alice@example.org", 10, 10)
        bob = ffi.init_identity(2, "bob@example.org", 10, 10)

        ver = ffi.verify_bundle("alice@example.org", "bob@example.org", 2, bob["bundle"])
        self.assertTrue(ver["valid"])
        self.assertEqual(len(ver["fingerprint"]), 64)

        sess_ab = ffi.init_session(alice["identity_state"], "alice@example.org", "bob@example.org", 2, bob["bundle"])
        enc = ffi.encrypt(
            alice["identity_state"],
            {"bob@example.org:2": sess_ab["session_state"]},
            "alice@example.org",
            _b64(b"hello live post-quantum world"),
            [{"jid": "bob@example.org", "device_id": 2}],
        )
        self.assertIsNotNone(enc["payload_b64"])
        env = enc["envelopes"][0]
        dec = ffi.decrypt(
            bob["identity_state"],
            None,
            "bob@example.org",
            "alice@example.org",
            1,
            env["kex"],
            env["envelope_b64"],
            enc["payload_b64"],
        )
        self.assertEqual(base64.b64decode(dec["plaintext_b64"]), b"hello live post-quantum world")


if __name__ == "__main__":
    unittest.main()
