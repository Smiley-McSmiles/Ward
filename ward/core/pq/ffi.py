"""Pure stdlib ctypes loader and C-ABI JSON wrappers for libward_pq (PQXDH + SPQR)."""

from __future__ import annotations

import ctypes
import ctypes.util
import json
import os
import sys
from pathlib import Path
from typing import Any

ABI_VERSION = 1


class LoadError(RuntimeError):
    """Raised when libward_pq cannot be found, loaded, or has an incompatible ABI version."""


class FfiError(RuntimeError):
    """Raised when a libward_pq C-ABI call returns ok=false or malformed JSON."""


def lib_filename() -> str:
    if sys.platform == "darwin":
        return "libward_pq.dylib"
    if os.name == "nt":
        return "ward_pq.dll"
    return "libward_pq.so"


def candidate_paths() -> list[str]:
    """Ordered search locations for libward_pq."""
    name = lib_filename()
    here = Path(__file__).resolve()
    repo_root = here.parents[3]
    out: list[str] = []
    env_path = os.environ.get("WARD_PQ_LIB", "").strip()
    if env_path:
        out.append(env_path)
    out.append(str(here.with_name(name)))
    out.append(str(repo_root / "rust" / "ward_pq" / "target" / "release" / name))
    out.append(str(repo_root / "rust" / "ward_pq" / "target" / "debug" / name))
    found = ctypes.util.find_library("ward_pq")
    if found:
        out.append(found)
    return out


_cached_key: str | None = None
_cached_lib: ctypes.CDLL | None = None
_last_error: str = ""


def _configure_signatures(lib: ctypes.CDLL) -> None:
    lib.ward_pq_abi_version.argtypes = []
    lib.ward_pq_abi_version.restype = ctypes.c_uint32

    lib.ward_pq_version.argtypes = []
    lib.ward_pq_version.restype = ctypes.c_char_p

    lib.ward_pq_free_str.argtypes = [ctypes.c_void_p]
    lib.ward_pq_free_str.restype = None

    lib.ward_pq_fingerprint.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
    lib.ward_pq_fingerprint.restype = ctypes.c_void_p

    lib.ward_pq_init_identity.argtypes = [ctypes.c_uint32, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32]
    lib.ward_pq_init_identity.restype = ctypes.c_void_p

    lib.ward_pq_rotate_prekeys.argtypes = [
        ctypes.c_char_p, ctypes.c_char_p,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_bool, ctypes.c_bool,
    ]
    lib.ward_pq_rotate_prekeys.restype = ctypes.c_void_p

    lib.ward_pq_export_bundle.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
    lib.ward_pq_export_bundle.restype = ctypes.c_void_p

    lib.ward_pq_verify_bundle.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p]
    lib.ward_pq_verify_bundle.restype = ctypes.c_void_p

    lib.ward_pq_init_session.argtypes = [
        ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p,
    ]
    lib.ward_pq_init_session.restype = ctypes.c_void_p

    lib.ward_pq_encrypt.argtypes = [
        ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p,
    ]
    lib.ward_pq_encrypt.restype = ctypes.c_void_p

    lib.ward_pq_decrypt.argtypes = [
        ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p,
        ctypes.c_uint32, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p,
    ]
    lib.ward_pq_decrypt.restype = ctypes.c_void_p


def load(reload: bool = False) -> ctypes.CDLL:
    """Load and return the configured libward_pq CDLL, or raise LoadError."""
    global _cached_key, _cached_lib, _last_error
    env_key = os.environ.get("WARD_PQ_LIB", "").strip()
    if not reload and _cached_lib is not None and _cached_key == env_key:
        return _cached_lib

    errors: list[str] = []
    for path in candidate_paths():
        # If it is a filesystem path (contains a separator), check existence first to give clearer errors
        if os.sep in path or (os.altsep and os.altsep in path):
            if not os.path.exists(path):
                errors.append("%s: not found" % path)
                continue
        try:
            lib = ctypes.CDLL(path)
            _configure_signatures(lib)
            abi = int(lib.ward_pq_abi_version())
            if abi != ABI_VERSION:
                raise LoadError("libward_pq ABI mismatch: expected %d, got %d (%s)" % (ABI_VERSION, abi, path))
            _cached_lib = lib
            _cached_key = env_key
            _last_error = ""
            return lib
        except LoadError as e:
            errors.append(str(e))
        except (OSError, AttributeError) as e:
            errors.append("%s: %s" % (path, e))

    _cached_lib = None
    _cached_key = None
    _last_error = "; ".join(errors) or "libward_pq not found"
    raise LoadError(_last_error)


def reset_cache() -> None:
    """Clear the cached CDLL handle (useful in tests)."""
    global _cached_key, _cached_lib, _last_error
    _cached_key = None
    _cached_lib = None
    _last_error = ""


def available() -> bool:
    """Return True if libward_pq loads cleanly and matches ABI_VERSION."""
    try:
        load()
        return True
    except LoadError:
        return False


def load_error() -> str:
    """Return the most recent LoadError description, or '' if loaded."""
    if available():
        return ""
    return _last_error


def _cstr(s: str | None) -> bytes | None:
    return None if s is None else s.encode("utf-8")


def _cjson(obj: Any) -> bytes | None:
    return None if obj is None else json.dumps(obj, separators=(",", ":")).encode("utf-8")


def _take_json(lib: ctypes.CDLL, ptr: int | None) -> Any:
    if not ptr:
        raise FfiError("libward_pq returned a NULL pointer")
    try:
        raw = ctypes.cast(ptr, ctypes.c_char_p).value
        if raw is None:
            raise FfiError("libward_pq returned an empty string pointer")
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise FfiError("invalid JSON from libward_pq: %s" % e) from e
    finally:
        lib.ward_pq_free_str(ptr)
    if not isinstance(payload, dict):
        raise FfiError("unexpected response type from libward_pq")
    if not payload.get("ok"):
        raise FfiError(str(payload.get("error") or "unknown libward_pq error"))
    return payload.get("data")


# ------------------------------------------------------------------ exact C-ABI wrappers
def ward_pq_abi_version() -> int:
    return int(load().ward_pq_abi_version())


def ward_pq_version() -> str:
    raw = load().ward_pq_version()
    return raw.decode("utf-8") if raw else ""


def ward_pq_free_str(ptr: int | ctypes.c_void_p | None) -> None:
    if ptr:
        load().ward_pq_free_str(ptr)


def ward_pq_fingerprint(ik_ed_b64: str, ik_x_b64: str) -> dict[str, Any]:
    lib = load()
    ptr = lib.ward_pq_fingerprint(_cstr(ik_ed_b64), _cstr(ik_x_b64))
    return _take_json(lib, ptr)


def ward_pq_init_identity(device_id: int, own_jid: str, num_opks: int = 100,
                          num_pqopks: int = 100) -> dict[str, Any]:
    lib = load()
    ptr = lib.ward_pq_init_identity(int(device_id), _cstr(own_jid), int(num_opks), int(num_pqopks))
    return _take_json(lib, ptr)


def ward_pq_rotate_prekeys(identity_state_json: str | dict[str, Any], own_jid: str, min_opks: int = 25,
                           target_opks: int = 100, min_pqopks: int = 25, target_pqopks: int = 100,
                           rotate_spk: bool = False, rotate_pqspk: bool = False) -> dict[str, Any]:
    lib = load()
    id_bytes = _cstr(identity_state_json) if isinstance(identity_state_json, str) else _cjson(identity_state_json)
    ptr = lib.ward_pq_rotate_prekeys(
        id_bytes, _cstr(own_jid),
        int(min_opks), int(target_opks), int(min_pqopks), int(target_pqopks),
        bool(rotate_spk), bool(rotate_pqspk),
    )
    return _take_json(lib, ptr)


def ward_pq_export_bundle(identity_state_json: str | dict[str, Any], own_jid: str) -> dict[str, Any]:
    lib = load()
    id_bytes = _cstr(identity_state_json) if isinstance(identity_state_json, str) else _cjson(identity_state_json)
    ptr = lib.ward_pq_export_bundle(id_bytes, _cstr(own_jid))
    return _take_json(lib, ptr)


def ward_pq_verify_bundle(own_jid: str, peer_jid: str, peer_device_id: int,
                          bundle_json: str | dict[str, Any]) -> dict[str, Any]:
    lib = load()
    b_bytes = _cstr(bundle_json) if isinstance(bundle_json, str) else _cjson(bundle_json)
    ptr = lib.ward_pq_verify_bundle(_cstr(own_jid), _cstr(peer_jid), int(peer_device_id), b_bytes)
    return _take_json(lib, ptr)


def ward_pq_init_session(identity_state_json: str | dict[str, Any], own_jid: str, peer_jid: str,
                         peer_device_id: int, peer_bundle_json: str | dict[str, Any]) -> dict[str, Any]:
    lib = load()
    id_bytes = _cstr(identity_state_json) if isinstance(identity_state_json, str) else _cjson(identity_state_json)
    b_bytes = _cstr(peer_bundle_json) if isinstance(peer_bundle_json, str) else _cjson(peer_bundle_json)
    ptr = lib.ward_pq_init_session(id_bytes, _cstr(own_jid), _cstr(peer_jid), int(peer_device_id), b_bytes)
    return _take_json(lib, ptr)


def ward_pq_encrypt(identity_state_json: str | dict[str, Any], sessions_map_json: str | dict[str, Any],
                    own_jid: str, plaintext_b64: str,
                    targets_json: str | list[dict[str, Any]]) -> dict[str, Any]:
    lib = load()
    id_bytes = _cstr(identity_state_json) if isinstance(identity_state_json, str) else _cjson(identity_state_json)
    s_bytes = _cstr(sessions_map_json) if isinstance(sessions_map_json, str) else _cjson(sessions_map_json)
    t_bytes = _cstr(targets_json) if isinstance(targets_json, str) else _cjson(targets_json)
    ptr = lib.ward_pq_encrypt(id_bytes, s_bytes, _cstr(own_jid), _cstr(plaintext_b64), t_bytes)
    return _take_json(lib, ptr)


def ward_pq_decrypt(identity_state_json: str | dict[str, Any], session_state_or_null: str | dict[str, Any] | None,
                    own_jid: str, sender_jid: str, sender_device_id: int, kex: str,
                    envelope_b64: str, payload_b64_or_null: str | None) -> dict[str, Any]:
    lib = load()
    id_bytes = _cstr(identity_state_json) if isinstance(identity_state_json, str) else _cjson(identity_state_json)
    if session_state_or_null is None:
        s_bytes = None
    elif isinstance(session_state_or_null, str):
        s_bytes = _cstr(session_state_or_null)
    else:
        s_bytes = _cjson(session_state_or_null)
    ptr = lib.ward_pq_decrypt(
        id_bytes, s_bytes, _cstr(own_jid), _cstr(sender_jid),
        int(sender_device_id), _cstr(kex), _cstr(envelope_b64), _cstr(payload_b64_or_null),
    )
    return _take_json(lib, ptr)


# ------------------------------------------------------------------ convenience aliases
def fingerprint(ik_ed_b64: str, ik_x_b64: str) -> str:
    return str(ward_pq_fingerprint(ik_ed_b64, ik_x_b64)["fingerprint"])


def init_identity(device_id: int, own_jid: str, num_opks: int = 100, num_pqopks: int = 100) -> dict[str, Any]:
    return ward_pq_init_identity(device_id, own_jid, num_opks, num_pqopks)


def rotate_prekeys(identity_state: dict[str, Any], own_jid: str, min_opks: int = 25, target_opks: int = 100,
                   min_pqopks: int = 25, target_pqopks: int = 100,
                   rotate_spk: bool = False, rotate_pqspk: bool = False) -> dict[str, Any]:
    return ward_pq_rotate_prekeys(
        identity_state, own_jid, min_opks, target_opks, min_pqopks, target_pqopks, rotate_spk, rotate_pqspk,
    )


def export_bundle(identity_state: dict[str, Any], own_jid: str) -> dict[str, Any]:
    return ward_pq_export_bundle(identity_state, own_jid)["bundle"]


def verify_bundle(own_jid: str, peer_jid: str, peer_device_id: int, bundle: dict[str, Any]) -> dict[str, Any]:
    return ward_pq_verify_bundle(own_jid, peer_jid, peer_device_id, bundle)


def init_session(identity_state: dict[str, Any], own_jid: str, peer_jid: str,
                 peer_device_id: int, peer_bundle: dict[str, Any]) -> dict[str, Any]:
    return ward_pq_init_session(identity_state, own_jid, peer_jid, peer_device_id, peer_bundle)


def encrypt(identity_state: dict[str, Any], sessions_map: dict[str, Any], own_jid: str,
            plaintext_b64: str, targets: list[dict[str, Any]]) -> dict[str, Any]:
    return ward_pq_encrypt(identity_state, sessions_map, own_jid, plaintext_b64, targets)


def decrypt(identity_state: dict[str, Any], session_state: dict[str, Any] | None, own_jid: str,
            sender_jid: str, sender_device_id: int, kex: str, envelope_b64: str,
            payload_b64: str | None) -> dict[str, Any]:
    return ward_pq_decrypt(
        identity_state, session_state, own_jid, sender_jid, sender_device_id, kex, envelope_b64, payload_b64,
    )
