"""End-to-end encryption policy: what happens to a message before it leaves, and after it arrives.

    Always (default)  never send unencrypted; if no device can receive, the message fails with a reason
    When available    encrypt if the contact has devices (or an OpenPGP key), otherwise send plain
    Off               plain

The policy comes from the chat (its encryption override), then the account, then Preferences.  A chat can also
be switched to OpenPGP (XEP-0373) instead of OMEMO.  Group chats can only be encrypted when members-only and
non-anonymous."""

from __future__ import annotations

import logging
from xml.etree import ElementTree as ET

from ..i18n import _
from .chat import EncryptionBlocked, Incoming

try:
    from .pq.service import PqNoPeerDevices
except Exception:
    class PqNoPeerDevices(EncryptionBlocked):  # type: ignore[no-redef]
        pass

log = logging.getLogger("ward.e2e")


class E2E:
    def __init__(self, core):
        self.core = core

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
        return self.core.settings.get("encryption.protocol", "pq") or "pq"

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
        elif preferred == "omemo-legacy":
            force = "omemo-legacy"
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
