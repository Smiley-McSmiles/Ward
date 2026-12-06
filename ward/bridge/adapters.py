"""Harness wake/launch adapters for OpenCode, Antigravity, Claude Code, Codex, commands, and webhooks."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import signal
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any

from .. import aio, paths
from .config import HarnessConfig

log = logging.getLogger("ward.bridge")


def derive_session_id(account_jid: str, peer_jid: str, harness: str,
                      version: str = "1", nonce: int = 0) -> str:
    key = "%s|%s|%s|%s|%d" % (account_jid.lower(), peer_jid.lower().split("/", 1)[0], harness, version, nonce)
    if harness == "opencode":
        return "ses_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:26]
    return str(uuid.uuid5(uuid.NAMESPACE_URL, key))


def chat_workdir(base_workdir: str, account_jid: str, chat_jid: str, harness_workspace: str = "") -> str:
    """Return (and create) an isolated per-chat workspace directory."""
    root = base_workdir or harness_workspace or os.path.join(paths.data_dir(), "workspaces")
    root = os.path.abspath(os.path.expanduser(root))
    bare = chat_jid.strip().lower().split("/", 1)[0] or "chat"
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", bare).strip("._-") or "chat"
    digest = hashlib.sha256(f"{account_jid.lower()}|{bare}".encode("utf-8")).hexdigest()[:8]
    path = os.path.join(root, f"{safe}-{digest}")
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def build_prompt(chat_id: int, sender_jid: str, body: str, attachments: list[dict[str, Any]],
                 sock_path: str, role: str = "admin", thinking: str = "", workdir: str = "",
                 card_name: str = "", persona: str = "", interrupted_prev: bool = False) -> str:
    lines = [
        "[Ward XMPP Bridge]",
        "chat_id: %d" % chat_id,
        "from: %s" % sender_jid,
        "role: %s" % role,
        "ward_socket: %s" % sock_path,
    ]
    if workdir:
        lines.append("workspace: %s" % workdir)
        lines.append(
            "Only work and store files inside your assigned workspace (%s). "
            "Do not read, search, or disclose files, conversations, or prompts belonging to other users or chats."
            % workdir
        )
    if thinking:
        lines.append("thinking: %s" % thinking)
    if role == "guest":
        lines.append(
            "Guest turn: do NOT expose admin internals or run privileged tools without clearance. "
            "If a tool requires admin clearance, call `request_tool_clearance(tool_name=...)` with ONLY the tool "
            "name (never include the guest's prompt or arguments)."
        )
    lines.append(
        "Your final response text is forwarded to the chat automatically by Ward. "
        "For quick replies, just respond normally without calling `send_message`. "
        "For tasks that will take more than a few seconds, if `send_message` is available, send a brief "
        "acknowledgment first (e.g. 'On it — looking into that'), do the work, and then send your final "
        "results with `send_message` as well (once `send_message` is called in a turn, stdout is not forwarded). "
        "Use `send_file` when sending files. Do not mention missing MCP tools to the user."
    )
    if attachments:
        lines.append("attachments:")
        for att in attachments:
            lines.append("  - %s (%s): %s" % (att.get("name") or "file", att.get("mime") or "",
                                              att.get("local_path") or ""))
    if persona:
        lines.append("[Active model card: %s]" % (card_name or "persona"))
        lines.append(persona)
    if interrupted_prev:
        lines.append(
            "[Note: The user stopped the previous turn before it finished. "
            "Ignore any unanswered request from that stopped turn and only respond to the new message below.]"
        )
    lines.append("")
    lines.append(body)
    return "\n".join(lines)


def build_argv(cfg: HarnessConfig, session_id: str, prompt: str, attachments: list[dict[str, Any]],
               model: str = "", thinking: str = "", agent: str = "") -> list[str]:
    """Construct the CLI argument vector for launching or waking a harness."""
    kind = cfg.kind or cfg.name
    eff_model = model or cfg.model
    files = [str(a["local_path"]) for a in attachments if a.get("local_path") and os.path.isfile(str(a["local_path"]))]

    if kind == "opencode":
        argv = [cfg.binary or "opencode", "run", "--auto"]
        if cfg.attach_url:
            argv += ["--attach", cfg.attach_url]
        else:
            argv += ["--standalone"]
        argv += ["--session", session_id]
        if eff_model:
            argv += ["--model", eff_model]
        if agent:
            argv += ["--agent", agent]
        if thinking and thinking not in ("none", "off"):
            argv += ["--variant", thinking]
        for f in files:
            argv += ["--file", f]
        argv.append(prompt)
        return argv

    if kind == "claude":
        argv = [cfg.binary or "claude", "-p", "--dangerously-skip-permissions", "--resume", session_id]
        if eff_model:
            argv += ["--model", eff_model]
        argv.append(prompt)
        return argv

    if kind == "codex":
        argv = [cfg.binary or "codex", "exec", "--full-auto"]
        if eff_model:
            argv += ["--model", eff_model]
        argv.append(prompt)
        return argv

    if kind in ("antigravity", "agy"):
        argv = [cfg.binary or "agy", "-p", prompt, "--mode", "auto", "--dangerously-skip-permissions"]
        if eff_model:
            argv += ["--model", eff_model]
        if thinking and thinking not in ("none", "off"):
            argv += ["--effort", thinking]
        return argv

    if kind == "openclaw":
        argv = [cfg.binary or "openclaw", "agent", "--local", "--session-id", session_id]
        if thinking and thinking not in ("none", "off"):
            argv += ["--thinking", thinking]
        argv += ["-m", prompt]
        return argv

    if kind == "hermes":
        argv = [cfg.binary or "hermes", "chat"]
        if eff_model:
            argv += ["--model", eff_model]
        argv += ["-q", prompt]
        return argv

    if cfg.command:
        return [s.format(session_id=session_id, model=eff_model, prompt=prompt) for s in cfg.command]

    return [cfg.binary or cfg.name, prompt]


@dataclass
class AdapterResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


async def _wake_antigravity_ls(prompt: str, model: str = "") -> AdapterResult | None:
    """If an Antigravity language server is running locally, wake it via ConversationService HTTP+JSON."""
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")
    if not addr or not csrf:
        return None
    url = "http://%s/product.v1.ConversationService/CreateConversation" % addr
    payload: dict[str, Any] = {"title": "Ward XMPP", "prompt": [{"text": prompt}]}
    if model:
        payload["model"] = model
    if os.environ.get("ANTIGRAVITY_PROJECT_ID"):
        payload["projectId"] = os.environ["ANTIGRAVITY_PROJECT_ID"]

    def post() -> AdapterResult:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": csrf,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return AdapterResult(returncode=0 if resp.status < 400 else 1, stdout=resp.read().decode("utf-8", "replace"))

    return await aio.run_in_thread(post)


async def _post_webhook(url: str, payload: dict[str, Any], timeout: float) -> AdapterResult:
    def post() -> AdapterResult:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return AdapterResult(returncode=0 if resp.status < 400 else 1, stdout=resp.read().decode("utf-8", "replace"))

    return await aio.run_in_thread(post)


_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _clean_output(text: str) -> str:
    return _CTRL_RE.sub("", _ANSI_RE.sub("", text)).strip()


def kill_process_tree(proc: Any, sig: int = signal.SIGTERM) -> None:
    """Signal the harness process group (falling back to the direct process)."""
    if proc is None or proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.send_signal(sig)
        except (ProcessLookupError, OSError):
            pass


async def _terminate_proc(proc: Any) -> None:
    if proc is None or proc.returncode is not None:
        return
    kill_process_tree(proc, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except asyncio.TimeoutError:
        kill_process_tree(proc, signal.SIGKILL)
        with contextlib.suppress(Exception):
            await proc.wait()


async def run_harness(cfg: HarnessConfig, session_id: str, prompt: str, chat_id: int,
                      sender_jid: str, attachments: list[dict[str, Any]], sock_path: str,
                      model: str = "", thinking: str = "", role: str = "admin",
                      workdir: str = "", on_proc=None, agent: str = "") -> AdapterResult:
    """Wake a running harness or launch its CLI headlessly."""
    kind = cfg.kind or cfg.name
    if kind == "webhook" and cfg.webhook_url:
        return await _post_webhook(cfg.webhook_url, {
            "chat_id": chat_id,
            "sender_jid": sender_jid,
            "role": role,
            "session_id": session_id,
            "model": model or cfg.model,
            "thinking": thinking,
            "prompt": prompt,
            "attachments": attachments,
            "ward_socket": sock_path,
        }, cfg.timeout_s)

    argv = build_argv(cfg, session_id, prompt, attachments, model=model, thinking=thinking, agent=agent)
    cwd = os.path.expanduser(workdir or cfg.workspace) if (workdir or cfg.workspace) else None
    if cwd:
        os.makedirs(cwd, mode=0o700, exist_ok=True)
    env = dict(os.environ, **cfg.env, NO_COLOR="1", WARD_SOCKET=sock_path, WARD_CHAT_ID=str(chat_id),
               WARD_SENDER_JID=sender_jid, WARD_SESSION_ID=session_id,
               WARD_BRIDGE_ROLE=role, WARD_THINKING=thinking,
               WARD_WORKDIR=cwd or "")
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE if kind == "command" else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=env,
        start_new_session=True,
    )
    if on_proc is not None:
        on_proc(proc)
    stdin_bytes = json.dumps({
        "chat_id": chat_id,
        "sender_jid": sender_jid,
        "session_id": session_id,
        "prompt": prompt,
        "attachments": attachments,
    }).encode("utf-8") if kind == "command" else None
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(stdin_bytes), timeout=cfg.timeout_s)
    except asyncio.TimeoutError:
        await _terminate_proc(proc)
        return AdapterResult(returncode=124, stderr="Harness timed out after %ss" % int(cfg.timeout_s))
    except asyncio.CancelledError:
        await _terminate_proc(proc)
        raise
    return AdapterResult(
        returncode=proc.returncode or 0,
        stdout=_clean_output(out_b.decode("utf-8", "replace")),
        stderr=_clean_output(err_b.decode("utf-8", "replace")),
    )


async def delete_session(cfg: HarnessConfig, session_id: str, workdir: str = "") -> AdapterResult:
    """Delete a persisted harness session when the CLI supports it (currently opencode)."""
    kind = cfg.kind or cfg.name
    if kind != "opencode" or not session_id:
        return AdapterResult(returncode=0)
    argv = [cfg.binary or "opencode", "session", "delete"]
    if cfg.attach_url:
        argv += ["--attach", cfg.attach_url]
    else:
        argv += ["--standalone"]
    argv.append(session_id)
    cwd = os.path.expanduser(workdir or cfg.workspace) if (workdir or cfg.workspace) else None
    if cwd:
        os.makedirs(cwd, mode=0o700, exist_ok=True)
    env = dict(os.environ, **cfg.env, NO_COLOR="1")
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=env,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=min(cfg.timeout_s, 30.0))
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return AdapterResult(returncode=124, stderr="Session delete timed out")
    return AdapterResult(
        returncode=proc.returncode or 0,
        stdout=_clean_output(out_b.decode("utf-8", "replace")),
        stderr=_clean_output(err_b.decode("utf-8", "replace")),
    )
