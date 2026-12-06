"""Headless runner, CLI API client, and CLI-only agent account setup (no GTK/Adwaita)."""

from __future__ import annotations

import asyncio
import fcntl
import getpass
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys

from . import aio, paths
from .api.server import ApiClient, ApiServer
from .bridge.config import config_path, load_config, resolve_model_alias
from .bridge.runner import BridgeRunner


async def run_headless(sock_path: str, with_bridge: bool = False,
                       harness: str = "", model: str = "", workdir: str = "") -> int:
    from .core.core import Core

    lock_path = sock_path + ".lock"
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    lock_fh = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock_fh.close()
        print(f"Another Ward headless instance is already running for {sock_path}.", file=sys.stderr)
        return 1
    lock_fh.write(f"{os.getpid()}\n")
    lock_fh.flush()

    core = Core()
    await core.start()
    bridge = None
    if with_bridge:
        cfg = load_config()
        if workdir:
            cfg.workdir = os.path.abspath(os.path.expanduser(workdir))
        if harness:
            h = harness.strip().lower()
            if h not in cfg.harnesses and h == "antigravity" and "agy" in cfg.harnesses:
                h = "agy"
            if h in cfg.harnesses:
                old_h = cfg.default_harness
                cfg.default_harness = h
                if cfg.guest_harness == old_h:
                    cfg.guest_harness = h
        if model:
            old_m = cfg.default_model
            resolved_m = resolve_model_alias(cfg, model.strip())
            cfg.default_model = resolved_m
            if cfg.guest_model == old_m:
                cfg.guest_model = resolved_m
        bridge = BridgeRunner(core, cfg, sock_path)
    server = ApiServer(core, sock_path, bridge=bridge)
    await server.start()

    stop_ev = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_ev.set)
        except NotImplementedError:
            pass
    try:
        await stop_ev.wait()
    finally:
        if bridge is not None:
            bridge.close()
        await server.stop()
        await core.shutdown()
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fh.close()
    return 0


async def run_api_call(sock_path: str, method: str, raw_params: str | None) -> int:
    params = json.loads(raw_params) if raw_params else {}
    timeout = float(params.get("timeout", 60.0)) + 5.0 if method == "wait_for_messages" else 30.0
    res = await ApiClient(sock_path).call(method, params, timeout=timeout)
    print(json.dumps(res, indent=2))
    return 0


async def run_setup_agent(jid: str = "", password_file: str = "", owners: list[str] | None = None,
                          harness: str = "", model: str = "") -> int:
    """Configure an isolated agent XMPP account and bridge.toml from the command line."""
    from .core.core import Core

    jid = (jid or input("Agent XMPP JID (e.g. bot@example.org): ")).strip()
    if "@" not in jid:
        print("error: invalid JID", file=sys.stderr)
        return 1
    if password_file:
        with open(os.path.expanduser(password_file), encoding="utf-8") as fh:
            password = fh.read().strip()
    else:
        password = getpass.getpass("Password for %s: " % jid)
    owner_list = [o.strip() for o in (owners or []) if o.strip()]
    if not owner_list:
        raw = input("Owner JID(s) allowed to command this agent (comma-separated, optional): ").strip()
        owner_list = [x.strip() for x in raw.split(",") if x.strip()]
    if not harness:
        harness = input("Default harness [opencode/agy/claude/codex] (default: agy): ").strip() or "agy"

    core = Core(connect=False)
    await core.start()
    try:
        await core.accounts.add(jid, password, store_mode="file")
    finally:
        await core.shutdown()

    cfg_file = config_path()
    os.makedirs(os.path.dirname(cfg_file), mode=0o700, exist_ok=True)
    if not os.path.exists(cfg_file):
        owners_toml = ", ".join(json.dumps(o) for o in owner_list)
        with open(cfg_file, "w", encoding="utf-8") as fh:
            fh.write(
                "[bridge]\n"
                "owners = [%s]\n"
                "default_harness = %s\n"
                "default_model = %s\n"
                "debounce_ms = 1200\n" % (owners_toml, json.dumps(harness), json.dumps(model))
            )
        os.chmod(cfg_file, 0o600)
    print("Configured agent account %s in %s" % (jid, paths.data_dir()))
    print("Bridge config: %s" % cfg_file)
    return 0


def install_systemd_service(profile: str = "", harness: str = "", model: str = "",
                            workdir: str = "", user: str = "", debug: bool = False) -> int:
    """Install and start a systemd auto-restarting service for headless bridge mode."""
    safe = re.sub(r"[^a-zA-Z0-9_.-]+", "-", profile.strip()).strip("-")
    unit_name = f"ward-{safe}.service" if safe else "ward.service"
    system_mode = bool(user)
    if system_mode:
        unit_dir = "/etc/systemd/system"
    else:
        unit_dir = os.path.join(os.path.expanduser("~"), ".config", "systemd", "user")
    os.makedirs(unit_dir, exist_ok=True)
    unit_path = os.path.join(unit_dir, unit_name)

    ward_bin = shutil.which("ward")
    cmd = [ward_bin] if ward_bin else [sys.executable, "-m", "ward"]
    if profile:
        cmd += ["--profile", profile]
    cmd += ["--headless", "--bridge"]
    if harness:
        cmd += ["--harness", harness]
    if model:
        cmd += ["--model", model]
    abs_workdir = os.path.abspath(os.path.expanduser(workdir)) if workdir else ""
    if abs_workdir:
        cmd += ["--workdir", abs_workdir]
    if debug:
        cmd.append("--debug")

    exec_start = " ".join(shlex.quote(arg) for arg in cmd)
    desc = f"Ward XMPP Bridge ({profile})" if profile else "Ward XMPP Bridge"
    service_lines = [
        "[Unit]",
        f"Description={desc}",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
    ]
    if user:
        import pwd
        pw = pwd.getpwnam(user)
        service_lines.append(f"User={user}")
        service_lines.append(f"Group={pw.pw_gid}")
    if abs_workdir:
        os.makedirs(abs_workdir, mode=0o750, exist_ok=True)
        if user:
            os.chown(abs_workdir, pw.pw_uid, pw.pw_gid)
        service_lines.append(f"WorkingDirectory={abs_workdir}")
    service_lines += [
        f"ExecStart={exec_start}",
        "Restart=on-failure",
        "RestartSec=5",
        "Environment=PYTHONUNBUFFERED=1",
        "Environment=GSETTINGS_BACKEND=memory",
        "NoNewPrivileges=yes",
        "PrivateTmp=yes",
    ]
    if system_mode and abs_workdir:
        rw_paths = [
            abs_workdir,
            os.path.join(pw.pw_dir, ".local", "share"),
            os.path.join(pw.pw_dir, ".local", "state"),
            os.path.join(pw.pw_dir, ".cache"),
            os.path.join(pw.pw_dir, ".config", "opencode"),
            os.path.join(pw.pw_dir, ".gemini"),
        ]
        for p in rw_paths:
            os.makedirs(p, mode=0o750, exist_ok=True)
            os.chown(p, pw.pw_uid, pw.pw_gid)
        service_lines += [
            "ProtectSystem=strict",
            "ProtectHome=read-only",
            "ReadWritePaths=" + " ".join(shlex.quote(p) for p in rw_paths),
        ]
    service_lines += [
        "",
        "[Install]",
        "WantedBy=multi-user.target" if system_mode else "WantedBy=default.target",
        "",
    ]
    unit_text = "\n".join(service_lines)
    with open(unit_path, "w", encoding="utf-8") as fh:
        fh.write(unit_text)
    print(f"Wrote systemd {'system' if system_mode else 'user'} unit: {unit_path}")

    sc_base = ["systemctl"] if system_mode else ["systemctl", "--user"]
    if not shutil.which("systemctl"):
        print("systemctl not found; enable manually with:")
        print(f"  {' '.join(sc_base)} daemon-reload && {' '.join(sc_base)} enable --now {unit_name}")
        return 0

    for args in (sc_base + ["daemon-reload"], sc_base + ["enable", "--now", unit_name]):
        res = subprocess.run(args, check=False)
        if res.returncode != 0:
            print(f"Command failed ({res.returncode}): {' '.join(args)}", file=sys.stderr)
            return res.returncode

    print(f"Started and enabled {unit_name} (Restart=on-failure).")
    print(f"Logs:   journalctl {'' if system_mode else '--user '}-u {unit_name} -f")
    print(f"Status: {' '.join(sc_base)} status {unit_name}")
    return 0
