"""SQLite storage for Ward PQ (tables pq_store and pq_devices), one namespace per account."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from ... import util
from ..omemo.trust import BLIND, DISTRUSTED, ENCRYPT_TO, TRUSTED, UI, UNDECIDED, VERIFIED

__all__ = [
    "BLIND", "DISTRUSTED", "ENCRYPT_TO", "TRUSTED", "UI", "UNDECIDED", "VERIFIED",
    "PqStorage",
]


class PqStorage:
    """Persistent state (pq_store) and device trust/metadata (pq_devices) for one account."""

    def __init__(self, db, account_id: int):
        self.db = db
        self.account_id = account_id

    # ------------------------------------------------------------------ pq_store (JSON k/v)
    async def get(self, key: str, default: Any = None) -> Any:
        v = await self.db.scalar(
            "SELECT value FROM pq_store WHERE account_id = ? AND key = ?",
            (self.account_id, key),
        )
        if v is None:
            return default
        return json.loads(v)

    async def put(self, key: str, value: Any) -> None:
        await self.db.execute(
            "INSERT INTO pq_store (account_id, key, value) VALUES (?, ?, ?) "
            "ON CONFLICT(account_id, key) DO UPDATE SET value = excluded.value",
            (self.account_id, key, json.dumps(value, separators=(",", ":"))),
        )

    async def delete(self, key: str) -> None:
        await self.db.execute(
            "DELETE FROM pq_store WHERE account_id = ? AND key = ?",
            (self.account_id, key),
        )

    async def load_identity(self) -> dict[str, Any] | None:
        return await self.get("identity")

    async def save_identity(self, identity_state: dict[str, Any]) -> None:
        await self.put("identity", identity_state)

    @staticmethod
    def session_key(jid: str, device_id: int) -> str:
        return "session:%s:%d" % (util.bare(jid), int(device_id))

    async def load_session(self, jid: str, device_id: int) -> dict[str, Any] | None:
        return await self.get(self.session_key(jid, device_id))

    async def save_session(self, jid: str, device_id: int, session_state: dict[str, Any]) -> None:
        await self.put(self.session_key(jid, device_id), session_state)

    async def delete_session(self, jid: str, device_id: int) -> bool:
        key = self.session_key(jid, device_id)

        def job(conn) -> bool:
            return conn.execute(
                "DELETE FROM pq_store WHERE account_id = ? AND key = ?",
                (self.account_id, key),
            ).rowcount > 0

        return await self.db.run(job)

    async def clear_sessions(self) -> int:
        """Delete all stored peer PQ sessions for this account while preserving identity and trust."""
        def job(conn) -> int:
            return conn.execute(
                "DELETE FROM pq_store WHERE account_id = ? AND key LIKE 'session:%'",
                (self.account_id,),
            ).rowcount

        return await self.db.run(job)

    async def count_sessions(self) -> int:
        cnt = await self.db.scalar(
            "SELECT COUNT(*) FROM pq_store WHERE account_id = ? AND key LIKE 'session:%'",
            (self.account_id,),
        )
        return int(cnt or 0)

    async def load_sessions_for(self, targets: Iterable[tuple[str, int]]) -> dict[str, dict[str, Any]]:
        """Load session states mapped as '<bare_jid>:<device_id>' -> state."""
        wanted = {"%s:%d" % (util.bare(j), int(d)): "session:%s:%d" % (util.bare(j), int(d)) for j, d in targets}
        if not wanted:
            return {}
        keys = list(wanted.values())
        placeholders = ",".join("?" * len(keys))
        rows = await self.db.fetchall(
            "SELECT key, value FROM pq_store WHERE account_id = ? AND key IN (%s)" % placeholders,
            (self.account_id, *keys),
        )
        by_store_key = {r["key"]: json.loads(r["value"]) for r in rows}
        out: dict[str, dict[str, Any]] = {}
        for target_key, store_key in wanted.items():
            if store_key in by_store_key:
                out[target_key] = by_store_key[store_key]
        return out

    async def save_encrypted_state(self, updated_sessions: dict[str, dict[str, Any]],
                                   identity_state: dict[str, Any] | None = None) -> None:
        """Atomically persist updated sessions (and optionally identity state) in a single transaction."""
        items: list[tuple[int, str, str]] = []
        if identity_state is not None:
            items.append((self.account_id, "identity", json.dumps(identity_state, separators=(",", ":"))))
        for k, v in updated_sessions.items():
            jid, _, dev_str = k.rpartition(":")
            if jid and dev_str.isdigit():
                skey = self.session_key(jid, int(dev_str))
                items.append((self.account_id, skey, json.dumps(v, separators=(",", ":"))))
        if not items:
            return

        def job(conn):
            conn.executemany(
                "INSERT INTO pq_store (account_id, key, value) VALUES (?, ?, ?) "
                "ON CONFLICT(account_id, key) DO UPDATE SET value = excluded.value",
                items,
            )

        await self.db.run(job)

    async def dump(self) -> dict[str, str]:
        rows = await self.db.fetchall(
            "SELECT key, value FROM pq_store WHERE account_id = ?",
            (self.account_id,),
        )
        return {r["key"]: r["value"] for r in rows}

    async def replace_all(self, data: dict[str, str]) -> None:
        def job(conn):
            conn.execute("DELETE FROM pq_store WHERE account_id = ?", (self.account_id,))
            conn.executemany(
                "INSERT INTO pq_store (account_id, key, value) VALUES (?, ?, ?)",
                [(self.account_id, k, v) for k, v in data.items()],
            )

        await self.db.run(job)

    async def wipe(self) -> None:
        def job(conn):
            conn.execute("DELETE FROM pq_store WHERE account_id = ?", (self.account_id,))
            conn.execute("DELETE FROM pq_devices WHERE account_id = ?", (self.account_id,))

        await self.db.run(job)

    # ------------------------------------------------------------------ pq_devices
    async def get_device(self, jid: str, device_id: int) -> dict[str, Any] | None:
        row = await self.db.fetchone(
            "SELECT * FROM pq_devices WHERE account_id = ? AND jid = ? AND device_id = ?",
            (self.account_id, util.bare(jid), int(device_id)),
        )
        return dict(row) if row is not None else None

    async def list_devices(self, jid: str | None = None) -> list[dict[str, Any]]:
        if jid is not None:
            rows = await self.db.fetchall(
                "SELECT * FROM pq_devices WHERE account_id = ? AND jid = ? ORDER BY device_id",
                (self.account_id, util.bare(jid)),
            )
        else:
            rows = await self.db.fetchall(
                "SELECT * FROM pq_devices WHERE account_id = ? ORDER BY jid, device_id",
                (self.account_id,),
            )
        return [dict(r) for r in rows]

    async def upsert_device(self, jid: str, device_id: int, *, label: str | None = None,
                            trust: str | None = None, fingerprint: str | None = None,
                            active: bool | None = None, first_seen: int | None = None,
                            last_message: int | None = None, verified_at: int | None = None) -> None:
        bare = util.bare(jid)
        dev_id = int(device_id)

        def job(conn):
            cur = conn.execute(
                "SELECT * FROM pq_devices WHERE account_id = ? AND jid = ? AND device_id = ?",
                (self.account_id, bare, dev_id),
            ).fetchone()
            if cur is None:
                conn.execute(
                    "INSERT INTO pq_devices (account_id, jid, device_id, label, trust, fingerprint, active, "
                    "first_seen, last_message, verified_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        self.account_id, bare, dev_id,
                        label or "",
                        trust or UNDECIDED,
                        (fingerprint or "").lower(),
                        1 if (active is None or active) else 0,
                        first_seen or 0,
                        last_message,
                        verified_at,
                    ),
                )
            else:
                new_label = cur["label"] if label is None else label
                new_trust = cur["trust"] if trust is None else trust
                new_fp = cur["fingerprint"] if fingerprint is None else fingerprint.lower()
                new_active = cur["active"] if active is None else (1 if active else 0)
                new_first = cur["first_seen"] if first_seen is None else (cur["first_seen"] or first_seen)
                new_last = cur["last_message"] if last_message is None else last_message
                new_ver = cur["verified_at"] if verified_at is None else verified_at
                conn.execute(
                    "UPDATE pq_devices SET label = ?, trust = ?, fingerprint = ?, active = ?, first_seen = ?, "
                    "last_message = ?, verified_at = ? WHERE account_id = ? AND jid = ? AND device_id = ?",
                    (new_label, new_trust, new_fp, new_active, new_first, new_last, new_ver,
                     self.account_id, bare, dev_id),
                )

        await self.db.run(job)

    async def sync_active_devices(self, jid: str, listed: dict[int, str], now_ms: int) -> None:
        """Mark devices in `listed` active (updating labels) and any others for `jid` inactive."""
        bare = util.bare(jid)

        def job(conn):
            existing = {
                r["device_id"]: r for r in conn.execute(
                    "SELECT * FROM pq_devices WHERE account_id = ? AND jid = ?",
                    (self.account_id, bare),
                ).fetchall()
            }
            for dev_id, label in listed.items():
                if dev_id not in existing:
                    conn.execute(
                        "INSERT INTO pq_devices (account_id, jid, device_id, label, trust, fingerprint, active, "
                        "first_seen) VALUES (?, ?, ?, ?, ?, '', 1, ?)",
                        (self.account_id, bare, dev_id, label, UNDECIDED, now_ms),
                    )
                else:
                    row = existing[dev_id]
                    conn.execute(
                        "UPDATE pq_devices SET active = 1, label = ? WHERE account_id = ? AND jid = ? AND device_id = ?",
                        (label if label else row["label"], self.account_id, bare, dev_id),
                    )
            for dev_id in existing:
                if dev_id not in listed:
                    conn.execute(
                        "UPDATE pq_devices SET active = 0 WHERE account_id = ? AND jid = ? AND device_id = ?",
                        (self.account_id, bare, dev_id),
                    )

        await self.db.run(job)

    async def set_trust(self, jid: str, device_id: int, level: str, verified_at: int | None = None) -> None:
        bare = util.bare(jid)
        if verified_at is not None:
            await self.db.execute(
                "UPDATE pq_devices SET trust = ?, verified_at = ? WHERE account_id = ? AND jid = ? AND device_id = ?",
                (level, verified_at, self.account_id, bare, int(device_id)),
            )
        else:
            await self.db.execute(
                "UPDATE pq_devices SET trust = ? WHERE account_id = ? AND jid = ? AND device_id = ?",
                (level, self.account_id, bare, int(device_id)),
            )

    async def forget_contact(self, jid: str) -> int:
        bare = util.bare(jid)
        sess_prefix = "session:%s:%%" % bare
        bundle_prefix = "bundle:%s:%%" % bare
        dlist_key = "device_list:%s" % bare

        def job(conn) -> int:
            c1 = conn.execute(
                "DELETE FROM pq_store WHERE account_id = ? AND (key LIKE ? OR key LIKE ? OR key = ?)",
                (self.account_id, sess_prefix, bundle_prefix, dlist_key),
            ).rowcount
            c2 = conn.execute(
                "DELETE FROM pq_devices WHERE account_id = ? AND jid = ?",
                (self.account_id, bare),
            ).rowcount
            return c1 + c2

        return await self.db.run(job)
