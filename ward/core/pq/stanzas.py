"""XML stanza and PEP payload codec for Ward PQ (urn:ward:pq:0)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from xml.etree import ElementTree as ET

from .. import stanzas as core_stanzas

NS_PQ = "urn:ward:pq:0"
NS_PQ_DEVICES = "urn:ward:pq:0:devices"
NS_PQ_BUNDLES = "urn:ward:pq:0:bundles:"
EME_NAME = "Ward PQ"
FALLBACK_BODY = "This message is encrypted with Ward PQ (PQXDH+SPQR). Your app does not support it, or this device was not added."

_VALID_KEX = ("pqxdh", "dr")


def _q(tag: str) -> str:
    return "{%s}%s" % (NS_PQ, tag)


def _req_text(parent: ET.Element, tag: str) -> str:
    child = parent.find(_q(tag))
    if child is None or not (child.text or "").strip():
        raise ValueError("missing <%s> in <%s>" % (tag, parent.tag))
    return (child.text or "").strip()


def _parse_id(raw: str | None, what: str = "id") -> int:
    if raw is None or not raw.strip():
        raise ValueError("missing %s attribute" % what)
    val = int(raw)
    if val < 0 or val > 0xFFFFFFFF:
        raise ValueError("invalid %s: %r" % (what, raw))
    return val


# ------------------------------------------------------------------ PEP device list
def build_device_list(devices: Mapping[int, str] | Iterable[tuple[int, str]] | Iterable[int]) -> ET.Element:
    """Build <devices xmlns='urn:ward:pq:0'><device id='...' [label='...']/></devices>."""
    root = ET.Element(_q("devices"))
    if isinstance(devices, Mapping):
        items = sorted(devices.items())
    else:
        pairs: list[tuple[int, str]] = []
        for entry in devices:
            if isinstance(entry, tuple):
                pairs.append((int(entry[0]), str(entry[1] or "")))
            else:
                pairs.append((int(entry), ""))
        items = sorted(pairs)
    for dev_id, label in items:
        attrs = {"id": str(int(dev_id))}
        if label:
            attrs["label"] = label
        ET.SubElement(root, _q("device"), attrs)
    return root


def parse_device_list(el: ET.Element) -> dict[int, str]:
    """Parse <devices xmlns='urn:ward:pq:0'> into {device_id: label}."""
    if el.tag != _q("devices"):
        raise ValueError("expected <devices xmlns=%r>, got %r" % (NS_PQ, el.tag))
    out: dict[int, str] = {}
    for child in el.findall(_q("device")):
        raw_id = child.get("id")
        if raw_id is None:
            continue
        try:
            dev_id = _parse_id(raw_id, "device id")
        except ValueError:
            continue
        if dev_id <= 0:
            continue
        out[dev_id] = (child.get("label") or "").strip()
    return out


# ------------------------------------------------------------------ PEP bundle
def build_bundle(bundle: Mapping[str, Any]) -> ET.Element:
    """Build <bundle xmlns='urn:ward:pq:0'> from the FFI bundle dict."""
    root = ET.Element(_q("bundle"))
    if bundle.get("device_id") is not None:
        root.set("id", str(int(bundle["device_id"])))
    ET.SubElement(root, _q("ik_ed")).text = str(bundle["ik_ed"])
    ET.SubElement(root, _q("ik_x")).text = str(bundle["ik_x"])
    ET.SubElement(root, _q("ik_bind_sig")).text = str(bundle["ik_bind_sig"])
    if bundle.get("fingerprint"):
        ET.SubElement(root, _q("fingerprint")).text = str(bundle["fingerprint"])

    spk = ET.SubElement(root, _q("spk"), {"id": str(int(bundle["spk_id"]))})
    spk.text = str(bundle["spk"])
    ET.SubElement(root, _q("spks")).text = str(bundle["spks"])

    pqspk = ET.SubElement(root, _q("pqspk"), {"id": str(int(bundle["pqspk_id"]))})
    pqspk.text = str(bundle["pqspk"])
    ET.SubElement(root, _q("pqspks")).text = str(bundle["pqspks"])

    opks_el = ET.SubElement(root, _q("opks"))
    for opk in bundle.get("opks") or ():
        el = ET.SubElement(opks_el, _q("opk"), {"id": str(int(opk["id"]))})
        el.text = str(opk["pk"])

    pqopks_el = ET.SubElement(root, _q("pqopks"))
    for pqopk in bundle.get("pqopks") or ():
        item = ET.SubElement(pqopks_el, _q("pqopk"), {"id": str(int(pqopk["id"]))})
        ET.SubElement(item, _q("ek")).text = str(pqopk["ek"])
        ET.SubElement(item, _q("sig")).text = str(pqopk["sig"])

    return root


def parse_bundle(el: ET.Element, device_id: int | None = None) -> dict[str, Any]:
    """Parse <bundle xmlns='urn:ward:pq:0'> into the FFI bundle dict."""
    if el.tag != _q("bundle"):
        raise ValueError("expected <bundle xmlns=%r>, got %r" % (NS_PQ, el.tag))

    dev_id = device_id
    if dev_id is None and el.get("id") is not None:
        dev_id = _parse_id(el.get("id"), "bundle id")
    if dev_id is None:
        raise ValueError("missing device_id for bundle")

    spk_el = el.find(_q("spk"))
    if spk_el is None or not (spk_el.text or "").strip():
        raise ValueError("missing <spk> in bundle")
    pqspk_el = el.find(_q("pqspk"))
    if pqspk_el is None or not (pqspk_el.text or "").strip():
        raise ValueError("missing <pqspk> in bundle")

    opks: list[dict[str, Any]] = []
    opks_el = el.find(_q("opks"))
    if opks_el is not None:
        for child in opks_el.findall(_q("opk")):
            pk = (child.text or "").strip()
            if pk:
                opks.append({"id": _parse_id(child.get("id"), "opk id"), "pk": pk})

    pqopks: list[dict[str, Any]] = []
    pqopks_el = el.find(_q("pqopks"))
    if pqopks_el is not None:
        for child in pqopks_el.findall(_q("pqopk")):
            pqopks.append({
                "id": _parse_id(child.get("id"), "pqopk id"),
                "ek": _req_text(child, "ek"),
                "sig": _req_text(child, "sig"),
            })

    fp_el = el.find(_q("fingerprint"))
    fp = (fp_el.text or "").strip().lower() if fp_el is not None and fp_el.text else ""

    out: dict[str, Any] = {
        "device_id": int(dev_id),
        "ik_ed": _req_text(el, "ik_ed"),
        "ik_x": _req_text(el, "ik_x"),
        "ik_bind_sig": _req_text(el, "ik_bind_sig"),
        "spk_id": _parse_id(spk_el.get("id"), "spk id"),
        "spk": (spk_el.text or "").strip(),
        "spks": _req_text(el, "spks"),
        "pqspk_id": _parse_id(pqspk_el.get("id"), "pqspk id"),
        "pqspk": (pqspk_el.text or "").strip(),
        "pqspks": _req_text(el, "pqspks"),
        "opks": opks,
        "pqopks": pqopks,
    }
    if fp:
        out["fingerprint"] = fp
    return out


# ------------------------------------------------------------------ message stanza
@dataclass
class PqKeyEnvelope:
    jid: str
    rid: int
    kex: str
    envelope_b64: str


@dataclass
class ParsedPqEncrypted:
    sid: int
    keys: list[PqKeyEnvelope] = field(default_factory=list)
    payload_b64: str | None = None

    def find_key(self, own_jid: str, own_device_id: int) -> PqKeyEnvelope | None:
        target_jid = own_jid.split("/")[0].lower()
        for k in self.keys:
            if k.jid.lower() == target_jid and k.rid == own_device_id:
                return k
        return None


def build_encrypted(sid: int, envelopes: Iterable[Mapping[str, Any]], payload_b64: str | None = None) -> ET.Element:
    """Build <encrypted xmlns='urn:ward:pq:0'> message element."""
    root = ET.Element(_q("encrypted"))
    header = ET.SubElement(root, _q("header"), {"sid": str(int(sid))})
    by_jid: dict[str, list[Mapping[str, Any]]] = {}
    for env in envelopes:
        jid = str(env["jid"]).split("/")[0].lower()
        by_jid.setdefault(jid, []).append(env)
    for jid, items in by_jid.items():
        keys_el = ET.SubElement(header, _q("keys"), {"jid": jid})
        for env in items:
            kex = str(env.get("kex") or "dr")
            if kex not in _VALID_KEX:
                raise ValueError("invalid kex %r" % kex)
            key_el = ET.SubElement(keys_el, _q("key"), {"rid": str(int(env["device_id"])), "kex": kex})
            key_el.text = str(env["envelope_b64"])
    if payload_b64 is not None and payload_b64.strip():
        ET.SubElement(root, _q("payload")).text = payload_b64.strip()
    return root


def parse_encrypted(el: ET.Element) -> ParsedPqEncrypted:
    """Parse <encrypted xmlns='urn:ward:pq:0'>."""
    if el.tag != _q("encrypted"):
        raise ValueError("expected <encrypted xmlns=%r>, got %r" % (NS_PQ, el.tag))
    header = el.find(_q("header"))
    if header is None:
        raise ValueError("missing <header> in <encrypted>")
    sid = _parse_id(header.get("sid"), "sid")
    keys: list[PqKeyEnvelope] = []
    for keys_el in header.findall(_q("keys")):
        jid = (keys_el.get("jid") or "").split("/")[0].lower()
        if not jid:
            continue
        for key_el in keys_el.findall(_q("key")):
            rid = _parse_id(key_el.get("rid"), "rid")
            kex = (key_el.get("kex") or "dr").strip().lower()
            if kex not in _VALID_KEX:
                raise ValueError("unsupported kex %r" % kex)
            env_b64 = (key_el.text or "").strip()
            if env_b64:
                keys.append(PqKeyEnvelope(jid=jid, rid=rid, kex=kex, envelope_b64=env_b64))
    payload_el = el.find(_q("payload"))
    payload_b64 = (payload_el.text or "").strip() if payload_el is not None else ""
    return ParsedPqEncrypted(sid=sid, keys=keys, payload_b64=payload_b64 or None)


def is_key_exchange(el: ET.Element | None) -> bool:
    """True when the PQ <encrypted> element carries only key material and no payload."""
    if el is None:
        return False
    payload = el.find(_q("payload"))
    return payload is None or not (payload.text or "").strip()


def add_eme(el: ET.Element) -> None:
    """Attach XEP-0380 Explicit Message Encryption hint for Ward PQ."""
    core_stanzas.add_eme(el, NS_PQ, EME_NAME)
