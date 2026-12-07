"""End-to-end encryption policy: what happens to a message before it leaves, and after it arrives.

    Always (default)  never send unencrypted; if no device can receive, the message fails with a reason
    When available    encrypt if the contact has devices (or an OpenPGP key), otherwise send plain
    Off               plain

The policy comes from the chat (its encryption override), then the account, then Preferences.  A chat can also
be switched to OpenPGP (XEP-0373) instead of OMEMO.  Group chats can only be encrypted when members-only and
non-anonymous."""

from __future__ import annotations

import logging
import time
from collections import deque
from typing import Any
from xml.etree import ElementTree as ET

from ..i18n import _
from .chat import EncryptionBlocked, Incoming

try:
    from .pq.service import PqNoPeerDevices
except Exception:
    class PqNoPeerDevices(EncryptionBlocked):  # type: ignore[no-redef]
        pass

log = logging.getLogger("ward.e2e")


def _format_age(seconds: int | None) -> str:
    if seconds is None:
        return "never"
    if seconds < 60:
        return "%ds ago" % seconds
    if seconds < 3600:
        return "%dm ago" % (seconds // 60)
    if seconds < 86400:
        return "%dh ago" % (seconds // 3600)
    return "%dd %dh ago" % (seconds // 86400, (seconds % 86400) // 3600)


class E2E:
    MAX_RECENT_ERRORS = 20

    def __init__(self, core):
        self.core = core
        self._recent_errors: deque[dict[str, Any]] = deque(maxlen=self.MAX_RECENT_ERRORS)

    def record_error(self, protocol: str, context: str, detail: str, account_id: int = 0) -> None:
        """Record a recent encryption/decryption error in the in-memory ring buffer."""
        self._recent_errors.append({
            "timestamp": int(time.time()),
            "protocol": protocol,
            "context": context,
            "detail": str(detail),
            "account_id": int(account_id or 0),
        })

    def recent_errors(self, account_id: int | None = None) -> list[dict[str, Any]]:
        if account_id is None:
            return list(self._recent_errors)
        return [e for e in self._recent_errors if e["account_id"] in (0, account_id)]

    async def diagnostics_report(self, session) -> str:
        """Run live PQ and OMEMO diagnostics for a session and format a monospace health report."""
        acc = session.account
        ts = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
        lines = [
            "=== Ward Encryption Diagnostics ===",
            "Account: %s" % acc.jid,
            "Status:  %s" % ("online" if session.online else "offline"),
            "Time:    %s" % ts,
            "",
        ]

        # Ward PQ section
        lines.append("[Ward PQ (PQXDH + SPQR)]")
        pq = getattr(self.core, "pq", None)
        if pq is None:
            lines.append("  Status: unavailable")
        else:
            try:
                d = await pq.diagnostics(session)
            except Exception as e:
                lines.append("  Error:  %s" % e)
            else:
                lines.append("  Available:         %s" % ("yes" if d.get("available") else "no"))
                lines.append("  Ready:             %s" % ("yes" if d.get("ready") else "no"))
                lines.append("  Device ID:         %s" % (d.get("device_id") if d.get("device_id") is not None else "none"))
                if d.get("fingerprint"):
                    fp = d["fingerprint"]
                    lines.append("  Fingerprint:       %s...%s" % (fp[:16], fp[-8:]))
                lines.append("  Remaining OPKs:    %d" % int(d.get("opk_count", 0)))
                lines.append("  Remaining PQOPKs:  %d" % int(d.get("pqopk_count", 0)))
                lines.append("  Active sessions:   %d" % int(d.get("session_count", 0)))
                lines.append("  Last SPK rotation: %s" % _format_age(d.get("last_spk_rotation_age_s")))
                if d.get("pep_checked"):
                    listed_str = "YES" if d.get("pep_listed") else "NO (missing!)"
                    bundle_str = "YES" if d.get("pep_bundle_present") else "NO (missing!)"
                    lines.append("  PEP device list:   %s (%d own device(s))" % (listed_str, int(d.get("pep_device_count", 0))))
                    lines.append("  PEP own bundle:    %s" % bundle_str)
                else:
                    lines.append("  PEP check:         skipped (offline)")
                if d.get("pep_error"):
                    lines.append("  PEP error:         %s" % d["pep_error"])

        lines.append("")
        lines.append("[OMEMO 2 / Legacy OMEMO]")
        omemo = getattr(self.core, "omemo", None)
        if omemo is None:
            lines.append("  Status: not installed")
        else:
            try:
                od = await omemo.diagnostics(session)
            except Exception as e:
                lines.append("  Error:  %s" % e)
            else:
                lines.append("  Available:         %s" % ("yes" if od.get("available") else "no"))
                lines.append("  Ready:             %s" % ("yes" if od.get("ready") else "no"))
                lines.append("  Device ID:         %s" % (od.get("device_id") if od.get("device_id") is not None else "none"))
                lines.append("  Active sessions:   %d" % int(od.get("session_count", 0)))
                lines.append("  Legacy OMEMO:      %s" % ("enabled" if od.get("legacy_enabled") else "disabled"))
                if od.get("pep_checked"):
                    o2_str = "YES" if od.get("pep_omemo2_listed") else "NO (missing!)"
                    lines.append("  PEP OMEMO 2 list:  %s (%d own device(s))" % (o2_str, int(od.get("pep_omemo2_count", 0))))
                    if od.get("legacy_enabled"):
                        o1_str = "YES" if od.get("pep_legacy_listed") else "NO (missing!)"
                        lines.append("  PEP legacy list:   %s (%d own device(s))" % (o1_str, int(od.get("pep_legacy_count", 0))))
                else:
                    lines.append("  PEP check:         skipped (offline)")
                if od.get("pep_error"):
                    lines.append("  PEP error:         %s" % od["pep_error"])

        lines.append("")
        errs = self.recent_errors(acc.id)
        lines.append("[Recent Encryption Errors (%d)]" % len(errs))
        if not errs:
            lines.append("  None")
        else:
            for err in reversed(errs):
                ets = time.strftime("%H:%M:%S", time.gmtime(err["timestamp"]))
                lines.append("  [%s] %s (%s): %s" % (ets, err["protocol"], err["context"], err["detail"]))

        return "\n".join(lines)

    # ------------------------------------------------------------------ policy
    def policy(self, chat) -> str:
        """always | available | off"""
        if chat.encryption == "off":
            return "off"
        acc = self.core.accounts.get(chat.account_id)
        pol = acc.option("encryption") if acc is not None else "default"
        if pol in (None, "", "default"):
            pol = self.core.settings["encryption.default"]
        if pol == "pq":
            pol = "always"
        if chat.encryption in ("omemo2", "omemo-legacy", "pq", "pqxdh", "spqr"):
            return "always"        # an explicitly chosen protocol version must never fall back to plain
        if chat.encryption in ("omemo", "pgp") and pol == "off":
            return "always"
        return pol

    def preferred_protocol(self, chat) -> str:
        """pq | omemo2 | omemo-legacy | pgp"""
        enc = chat.encryption
        if enc in ("pq", "pqxdh", "spqr"):
            return "pq"
        if enc in ("omemo", "omemo-legacy"):
            return "omemo-legacy"
        if enc in ("omemo2", "pgp"):
            return enc
        acc = self.core.accounts.get(chat.account_id)
        if acc is not None and acc.option("encryption") == "pq":
            return "pq"
        return self.core.settings.get("encryption.protocol", "omemo-legacy") or "omemo-legacy"

    def _omemo_has_peer_devices(self, omemo, account_id: int, jid: str) -> bool:
        if omemo is None or not getattr(omemo, "available", False):
            return False
        fn = getattr(omemo, "has_peer_devices", None)
        if callable(fn):
            return bool(fn(account_id, jid))
        devs = getattr(omemo, "_devices", None)
        return bool(devs.get((account_id, jid))) if isinstance(devs, dict) else False

    def method(self, chat) -> str:
        """pq | omemo | pgp | none"""
        if self.policy(chat) == "off":
            return "none"
        if chat.encryption == "pgp":
            return "pgp"
        if chat.encryption in ("pq", "pqxdh", "spqr"):
            return "pq"
        if chat.encryption in ("omemo", "omemo2", "omemo-legacy"):
            return "omemo"
        acc = self.core.accounts.get(chat.account_id)
        if acc is not None and acc.option("encryption") == "pq":
            return "pq"
        pref = self.preferred_protocol(chat)
        pq = getattr(self.core, "pq", None)
        pq_ok = pq is not None and pq.available
        omemo = self.core.omemo
        omemo_ok = omemo is not None and omemo.available

        if pref == "pq":
            if not pq_ok:
                return "omemo"
            if chat.type == "chat":
                if pq.has_peer_devices(chat.account_id, chat.jid):
                    return "pq"
                if omemo_ok and self._omemo_has_peer_devices(omemo, chat.account_id, chat.jid):
                    return "omemo"
                return "pq"
            if chat.type == "groupchat" and chat.encryptable:
                recips = self.core.muc.encryption_recipients(chat)
                if recips and all(pq.has_peer_devices(chat.account_id, j) for j in recips):
                    return "pq"
                if recips and omemo_ok and any(
                    not pq.has_peer_devices(chat.account_id, j) and self._omemo_has_peer_devices(omemo, chat.account_id, j)
                    for j in recips
                ):
                    return "omemo"
            return "pq"

        if not omemo_ok:
            return "pq" if pq_ok else "omemo"
        if pq_ok:
            if chat.type == "chat":
                if pq.has_peer_devices(chat.account_id, chat.jid) and \
                        not self._omemo_has_peer_devices(omemo, chat.account_id, chat.jid):
                    return "pq"
            elif chat.type == "groupchat" and chat.encryptable:
                recips = self.core.muc.encryption_recipients(chat)
                if recips and all(pq.has_peer_devices(chat.account_id, j) for j in recips) and \
                        not all(self._omemo_has_peer_devices(omemo, chat.account_id, j) for j in recips):
                    return "pq"
        return "omemo"

    def effective_protocol(self, chat) -> str:
        """Resolve concrete protocol: pq | omemo2 | omemo-legacy | pgp | none."""
        meth = self.method(chat)
        if meth in ("none", "pgp", "pq"):
            return meth
        omemo = self.core.omemo
        if omemo is None:
            return "omemo2"
        if chat.encryption == "omemo2":
            return "omemo2"
        if chat.encryption in ("omemo", "omemo-legacy"):
            return "omemo-legacy"
        pref = self.preferred_protocol(chat)
        state, _reason = omemo.describe(chat)
        if state == "omemo-legacy":
            return "omemo-legacy"
        if pref == "omemo-legacy" and omemo.legacy_enabled:
            devs = omemo._devices.get((chat.account_id, chat.jid))
            if not devs or any(
                "eu.siacs.conversations.axolotl" in getattr(d, "namespaces", ())
                for d in devs
            ):
                return "omemo-legacy"
        return "omemo2"

    def describe(self, chat) -> tuple[str, str]:
        """(state, reason) for the chat header: what will happen to the next message, in plain words."""
        meth = self.method(chat)
        if meth == "none":
            return "plain", _("Encryption is off for this chat")
        if chat.type == "groupchat" and not chat.encryptable:
            if self.policy(chat) == "always" and chat.encryption in ("pq", "pqxdh", "spqr", "omemo", "omemo2",
                                                                     "omemo-legacy", "pgp"):
                return "blocked", _("This group cannot be encrypted: it is public or members can't see each "
                                    "other's addresses")
            return "plain", _("Public groups are not encrypted")
        if meth == "pgp":
            if self.core.pgp is None:
                return "blocked", _("OpenPGP is not available")
            return self.core.pgp.describe(chat)
        if meth == "pq":
            pq = getattr(self.core, "pq", None)
            if pq is None or not pq.available:
                if self.policy(chat) == "always":
                    return "blocked", _("Ward PQ encryption (PQXDH+SPQR) is not available")
                return "plain", _("Ward PQ encryption (PQXDH+SPQR) is not available")
            return pq.describe(chat)
        omemo = self.core.omemo
        if omemo is None or not omemo.available:
            if self.policy(chat) == "always":
                return "blocked", _("Encryption support (OMEMO) is not installed")
            return "plain", _("Encryption support (OMEMO) is not installed")
        return omemo.describe(chat)

    def refresh(self, chat) -> None:
        state, reason = self.describe(chat)
        chat.update(encryption_state=state, encryption_reason=reason)

    def history_sync(self, session, started: bool) -> None:
        if self.core.omemo is not None:
            self.core.omemo.history_sync(session, started)
        pq = getattr(self.core, "pq", None)
        if pq is not None:
            pq.history_sync(session, started)

    # ------------------------------------------------------------------ outgoing
    async def _prepare_omemo(self, session):
        omemo = self.core.omemo
        usable = omemo is not None and omemo.available
        if usable and not omemo.ready(session):
            try:
                await omemo.manager(session)       # still starting up after login: wait for it
            except Exception as e:
                log.warning("OMEMO is not ready: %s", e)
                usable = False
        return omemo if usable else None

    async def _encrypt_omemo(self, omemo, session, chat, el: ET.Element, policy: str, force: str) -> tuple[ET.Element, str]:
        try:
            return await omemo.encrypt(session, chat, el, force=force)
        except EncryptionBlocked:
            if policy == "always":
                raise
            return el, ""

    async def encrypt(self, session, chat, el: ET.Element) -> tuple[ET.Element, str]:
        """Returns (stanza to send, encryption used: '' | pq | omemo | omemo2 | pgp) or raises EncryptionBlocked."""
        meth = self.method(chat)
        policy = self.policy(chat)
        has_payload = el.find("{jabber:client}body") is not None or any(
            child.tag.endswith("}reactions") or child.tag.endswith("}reply") for child in el)
        if meth == "none" or not has_payload:
            return el, ""
        if chat.type == "groupchat" and not chat.encryptable:
            if policy == "always" and chat.encryption in ("pq", "pqxdh", "spqr", "omemo", "omemo2",
                                                          "omemo-legacy", "pgp"):
                raise EncryptionBlocked(_("This group cannot be encrypted"))
            return el, ""
        if meth == "pgp":
            if self.core.pgp is None:
                raise EncryptionBlocked(_("OpenPGP is not available"))
            return await self.core.pgp.encrypt(session, chat, el), "pgp"

        acc = self.core.accounts.get(chat.account_id)
        account_forced_pq = acc is not None and acc.option("encryption") == "pq"
        allow_pq_fallback = chat.encryption in ("", "default") and not account_forced_pq
        preferred = self.preferred_protocol(chat)

        if meth == "pq":
            pq = getattr(self.core, "pq", None)
            if pq is None or not pq.available:
                if policy == "always":
                    raise EncryptionBlocked(_("Ward PQ encryption (PQXDH+SPQR) is not available, so the message was not sent."))
                return el, ""
            try:
                return await pq.encrypt(session, chat, el)
            except PqNoPeerDevices:
                if allow_pq_fallback:
                    omemo = await self._prepare_omemo(session)
                    if omemo is not None:
                        return await self._encrypt_omemo(omemo, session, chat, el, policy, force="")
                if policy == "always":
                    raise
                return el, ""
            except EncryptionBlocked:
                if policy == "always":
                    raise
                return el, ""

        omemo = await self._prepare_omemo(session)
        if omemo is None:
            if policy == "always":
                raise EncryptionBlocked(_("Encryption (OMEMO) is not available, so the message was not sent. "
                                          "Install the OMEMO libraries or turn encryption off for this chat."))
            return el, ""
        if chat.encryption == "omemo2":
            force = "omemo2"
        elif chat.encryption in ("omemo", "omemo-legacy"):
            force = "omemo-legacy"
        elif preferred == "omemo-legacy":
            force = "prefer-legacy"
        else:
            force = ""
        return await self._encrypt_omemo(omemo, session, chat, el, policy, force=force)

    # ------------------------------------------------------------------ incoming
    async def decrypt(self, session, el: ET.Element, inc: Incoming, is_pm: bool = False) -> None:
        """Replace inc.pm with the decrypted content, or set inc.decrypt_error to a readable reason."""
        pm = inc.pm
        if pm.pq is not None:
            pq = getattr(self.core, "pq", None)
            if pq is None or not pq.available:
                inc.decrypt_error = _("This message is encrypted with Ward PQ, which is not available here")
                inc.encryption = "pq"
                return
            await pq.decrypt(session, el, inc, is_pm=is_pm)
            return
        if pm.openpgp is not None:
            if self.core.pgp is None:
                inc.decrypt_error = _("This message is encrypted with OpenPGP, which is not set up here")
                inc.encryption = "pgp"
                return
            await self.core.pgp.decrypt(session, el, inc)
            return
        omemo = self.core.omemo
        if omemo is None or not omemo.available:
            inc.encryption = "omemo2" if pm.omemo2 is not None else "omemo"
            inc.decrypt_error = _("This message is encrypted with OMEMO, which is not installed here")
            return
        await omemo.decrypt(session, el, inc, is_pm=is_pm)
