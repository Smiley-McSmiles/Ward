"""Unit tests for ward.bridge (commands, aliases, thinking, MUC, invites, and private tool clearance)."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from types import SimpleNamespace

from ward.bridge.adapters import _clean_output, build_argv, derive_session_id
from ward.bridge.commands import is_admin_command, parse_command
from ward.bridge.config import BridgeConfig, HarnessConfig, load_config, resolve_model_alias
from ward.bridge.runner import BridgeRunner


class _FakeMessaging:
    def __init__(self):
        self._cbs: dict[int, object] = {}
        self._seq = 0
        self.sent: list[tuple[int, str]] = []

    def connect(self, _name: str, cb):
        self._seq += 1
        self._cbs[self._seq] = cb
        return self._seq

    def handler_is_connected(self, hid: int) -> bool:
        return hid in self._cbs

    def disconnect(self, hid: int) -> None:
        self._cbs.pop(hid, None)

    async def send_text(self, chat, body: str, reply_to=None):
        self.sent.append((chat.id, body))


class BridgeTests(unittest.TestCase):
    def test_parse_command_and_permissions(self):
        self.assertEqual(parse_command("!help"), ("help", ""))
        self.assertEqual(parse_command("!accept"), ("accept", ""))
        self.assertEqual(parse_command("!deny"), ("deny", ""))
        self.assertEqual(parse_command("!decline"), ("deny", ""))
        self.assertEqual(parse_command("!thinking medium"), ("thinking", "medium"))
        self.assertEqual(parse_command("!invite test@sonder.guru"), ("invite", "test@sonder.guru"))
        self.assertTrue(is_admin_command("invite"))
        self.assertTrue(is_admin_command("thinking"))
        self.assertFalse(is_admin_command("help"))
        self.assertFalse(is_admin_command("new"))
        self.assertIsNone(parse_command("/model foo"))
        self.assertIsNone(parse_command("!unknown arg"))

    def test_aliases_and_adapters(self):
        with tempfile.NamedTemporaryFile("w", suffix=".toml") as fh:
            fh.write(
                '[bridge]\n'
                'owners = ["Owner@Example.org/phone"]\n'
                'default_harness = "antigravity"\n'
                'allow_guests = true\n'
            )
            fh.flush()
            cfg = load_config(fh.name)
        self.assertTrue(cfg.allow_guests)
        self.assertEqual(resolve_model_alias(cfg, "hydrogen"), "gemini-4-hydrogen-medium")

        s1 = derive_session_id("bot@ex.org", "alice@ex.org/phone", "opencode")
        s2 = derive_session_id("bot@ex.org", "alice@ex.org/laptop", "opencode")
        self.assertEqual(s1, s2)
        self.assertTrue(s1.startswith("ses_"))
        self.assertEqual(len(s1), 30)

        argv = build_argv(HarnessConfig(name="opencode", kind="opencode"), s1, "hi", [],
                          model="openrouter/x", thinking="medium")
        self.assertIn("--auto", argv)
        self.assertIn("--standalone", argv)
        self.assertIn("--variant", argv)
        self.assertIn("medium", argv)

        argv_attach = build_argv(HarnessConfig(name="opencode", kind="opencode", attach_url="http://127.0.0.1:49374"),
                                 s1, "hi", [])
        self.assertNotIn("--standalone", argv_attach)
        self.assertIn("--attach", argv_attach)

        self.assertEqual(_clean_output("\x1b[31mError:\x1b[0m \x07bad\n"), "Error: bad")

        claude_argv = build_argv(HarnessConfig(name="claude", kind="claude"), s1, "hi", [], model="sonnet")
        self.assertEqual(claude_argv, ["claude", "-p", "--dangerously-skip-permissions",
                                       "--resume", s1, "--model", "sonnet", "hi"])

        codex_argv = build_argv(HarnessConfig(name="codex", kind="codex"), s1, "hi", [], model="gpt-5")
        self.assertEqual(codex_argv, ["codex", "exec", "--full-auto", "--model", "gpt-5", "hi"])

        openclaw_argv = build_argv(HarnessConfig(name="openclaw", kind="openclaw"), s1, "hi", [], thinking="high")
        self.assertEqual(openclaw_argv, ["openclaw", "agent", "--local", "--session-id", s1,
                                         "--thinking", "high", "-m", "hi"])

        hermes_argv = build_argv(HarnessConfig(name="hermes", kind="hermes"), s1, "hi", [], model="hermes-3")
        self.assertEqual(hermes_argv, ["hermes", "chat", "--model", "hermes-3", "-q", "hi"])

        agy_argv = build_argv(HarnessConfig(name="agy", kind="antigravity"), s1, "hi", [],
                              model="gemini-4-hydrogen-medium", thinking="high")
        self.assertEqual(agy_argv, ["agy", "-p", "hi", "--mode", "auto", "--dangerously-skip-permissions",
                                    "--model", "gemini-4-hydrogen-medium", "--effort", "high"])

        import os
        from ward.bridge.adapters import chat_workdir

        with tempfile.TemporaryDirectory() as tmp:
            d1 = chat_workdir(tmp, "bot@sonder.guru", "alice@sonder.guru/phone")
            d2 = chat_workdir(tmp, "bot@sonder.guru", "bob@sonder.guru/laptop")
            self.assertNotEqual(d1, d2)
            self.assertTrue(os.path.isdir(d1) and os.path.isdir(d2))
            self.assertEqual(d1, chat_workdir(tmp, "bot@sonder.guru", "alice@sonder.guru"))

    def test_admin_guest_commands_invite_and_private_tool_clearance(self):
        messaging = _FakeMessaging()
        invited: list[str] = []
        accepted: list[str] = []
        admin_chat = SimpleNamespace(id=1, account_id=1, jid="owner@ex.org", type="chat")
        guest_chat = SimpleNamespace(id=2, account_id=1, jid="guest@ex.org", type="chat")
        room_chat = SimpleNamespace(id=3, account_id=1, jid="room@conf.ex.org", type="groupchat", nick="bot")

        class _Roster:
            async def add_contact(self, _sess, jid):
                invited.append(jid)

        class _Chats:
            def find(self, _aid, jid):
                return {"owner@ex.org": admin_chat, "guest@ex.org": guest_chat,
                        "room@conf.ex.org": room_chat}.get(jid)

            async def get_or_create(self, _aid, jid):
                return self.find(_aid, jid) or admin_chat

        async def accept_req(_acc, jid):
            accepted.append(jid)

        core = SimpleNamespace(
            messaging=messaging,
            accounts=SimpleNamespace(
                list=lambda: [SimpleNamespace(id=1, jid="bot@ex.org")],
                get=lambda _id: SimpleNamespace(id=1, jid="bot@ex.org"),
            ),
            sessions={1: SimpleNamespace(online=True)},
            roster=_Roster(),
            chats=_Chats(),
            requests=SimpleNamespace(items=lambda: [SimpleNamespace(account_id=1, jid="new@ex.org", encryption="omemo2")]),
            accept_request=accept_req,
            pq=SimpleNamespace(available=True),
            omemo=SimpleNamespace(available=True),
        )
        cfg = BridgeConfig(
            owners=["owner@ex.org"],
            harnesses={
                "opencode": HarnessConfig(name="opencode", kind="opencode"),
                "antigravity": HarnessConfig(name="antigravity", kind="antigravity"),
            },
        )
        runner = BridgeRunner(core, cfg, "/tmp/ward.sock")

        async def run():
            # Guest cannot run admin-only commands
            guest_cmd = SimpleNamespace(outgoing=False, kind="text", sender_jid="guest@ex.org",
                                        body="!invite test@sonder.guru", attachments=[])
            await runner._handle_inbound(guest_chat, guest_cmd, "guest@ex.org", is_admin=False)
            self.assertEqual(messaging.sent[-1], (2, "Permission denied: admin only."))

            # Admin !model alias, !thinking, and !invite
            await runner._run_command(admin_chat, "harness", "antigravity", is_admin=True)
            await runner._run_command(admin_chat, "model", "hydrogen", is_admin=True)
            await runner._run_command(admin_chat, "thinking", "", is_admin=True)
            self.assertIn("medium", messaging.sent[-1][1])
            await runner._run_command(admin_chat, "thinking", "medium", is_admin=True)
            await runner._run_command(admin_chat, "invite", "test@sonder.guru", is_admin=True)
            self.assertEqual(invited, ["test@sonder.guru"])

            # Incoming contact request notifies admin (with pre-quantum warning when OMEMO 2), shorthand !accept approves it
            await runner._check_requests()
            self.assertIn("pre-quantum OMEMO 2", messaging.sent[-1][1])
            self.assertIn("Reply `approve` or `deny`", messaging.sent[-1][1])
            # Duplicate _on_pre_quantum_chat notification for the same peer is suppressed; new peer alerts admin
            runner._on_pre_quantum_chat(core, admin_chat, "new@ex.org", "omemo2")
            before_count = len(messaging.sent)
            runner._on_pre_quantum_chat(core, admin_chat, "other@ex.org", "omemo")
            await asyncio.sleep(0.02)
            self.assertEqual(len(messaging.sent), before_count + 1)
            self.assertIn("OMEMO (0.3)", messaging.sent[-1][1])
            await runner._run_command(admin_chat, "accept", "", is_admin=True)
            self.assertEqual(accepted, ["new@ex.org"])

            # Private guest tool clearance: admin sees only tool name, not guest's prompt
            clearance_task = asyncio.create_task(
                runner.request_tool_clearance("guest@ex.org", "web_search", timeout=2.0)
            )
            await asyncio.sleep(0.05)
            self.assertIn("web_search", messaging.sent[-1][1])
            await runner._run_command(admin_chat, "accept", "", is_admin=True)
            self.assertTrue(await clearance_task)

            # Group chat works without @botname when room_respond == "always"
            room_msg = SimpleNamespace(outgoing=False, kind="text", sender_jid="guest@ex.org",
                                       body="!status", attachments=[])
            await runner._handle_inbound(room_chat, room_msg, "guest@ex.org", is_admin=False)
            self.assertEqual(messaging.sent[-1][0], 3)
            self.assertIn("PQ: on", messaging.sent[-1][1])

            # mark_mcp_reply sets replied_via_mcp on existing ChatState
            st = runner._state_for(admin_chat.id, True)
            st.replied_via_mcp = False
            runner.mark_mcp_reply(admin_chat.id)
            self.assertTrue(st.replied_via_mcp)

        asyncio.run(run())
        runner.close()

    def test_per_chat_turn_queueing_and_stop(self):
        from unittest.mock import patch

        messaging = _FakeMessaging()
        messaging.set_chat_state = lambda *_a, **_kw: None
        chat = SimpleNamespace(id=10, account_id=1, jid="owner@ex.org", type="chat")
        core = SimpleNamespace(
            messaging=messaging,
            accounts=SimpleNamespace(
                list=lambda: [SimpleNamespace(id=1, jid="bot@ex.org")],
                get=lambda _id: SimpleNamespace(id=1, jid="bot@ex.org"),
            ),
            sessions={1: SimpleNamespace(online=True)},
            pq=SimpleNamespace(available=True),
            omemo=SimpleNamespace(available=True),
        )
        with tempfile.TemporaryDirectory() as tmp:
            cfg = BridgeConfig(
                owners=["owner@ex.org"],
                debounce_ms=10,
                workdir=tmp,
                harnesses={"opencode": HarnessConfig(name="opencode", kind="opencode")},
            )
            runner = BridgeRunner(core, cfg, "")

            active = 0
            max_active = 0
            prompts: list[str] = []
            turn1_started = asyncio.Event()
            turn1_release = asyncio.Event()
            turn2_done = asyncio.Event()

            async def fake_run_harness(_cfg, _sid, prompt, *_a, **_kw):
                nonlocal active, max_active
                active += 1
                max_active = max(max_active, active)
                prompts.append(prompt)
                try:
                    if len(prompts) == 1:
                        turn1_started.set()
                        await turn1_release.wait()
                        return SimpleNamespace(returncode=0, stdout="reply-1", stderr="")
                    turn2_done.set()
                    return SimpleNamespace(returncode=0, stdout="reply-2", stderr="")
                finally:
                    active -= 1

            async def run():
                with patch("ward.bridge.runner.run_harness", side_effect=fake_run_harness):
                    m1 = SimpleNamespace(outgoing=False, kind="text", sender_jid="owner@ex.org",
                                         body="first prompt", attachments=[])
                    await runner._handle_inbound(chat, m1, "owner@ex.org", is_admin=True)
                    await asyncio.wait_for(turn1_started.wait(), timeout=2.0)

                    # Two follow-up messages arrive mid-turn; both must queue instead of spawning parallel runs
                    m2 = SimpleNamespace(outgoing=False, kind="text", sender_jid="owner@ex.org",
                                         body="follow up A", attachments=[])
                    m3 = SimpleNamespace(outgoing=False, kind="text", sender_jid="owner@ex.org",
                                         body="follow up B", attachments=[])
                    await runner._handle_inbound(chat, m2, "owner@ex.org", is_admin=True)
                    await runner._handle_inbound(chat, m3, "owner@ex.org", is_admin=True)
                    await asyncio.sleep(0.05)
                    self.assertEqual(max_active, 1)
                    self.assertEqual(len(prompts), 1)

                    # Status reports both Running and Queued count
                    await runner._run_command(chat, "status", "", is_admin=True)
                    self.assertIn("Running: yes | Queued: 2", messaging.sent[-1][1])

                    # Release turn 1 -> turn 2 should automatically drain with both follow-ups merged
                    turn1_release.set()
                    await asyncio.wait_for(turn2_done.wait(), timeout=2.0)
                    await asyncio.sleep(0.05)
                    self.assertEqual(max_active, 1)
                    self.assertEqual(len(prompts), 2)
                    self.assertIn("follow up A\nfollow up B", prompts[1])
                    self.assertIn((10, "reply-1"), messaging.sent)
                    self.assertIn((10, "reply-2"), messaging.sent)

                    # Test stop cancels active turn AND drops queued follow-ups
                    turn1_started.clear()
                    turn1_release.clear()
                    prompts.clear()
                    m4 = SimpleNamespace(outgoing=False, kind="text", sender_jid="owner@ex.org",
                                         body="long turn", attachments=[])
                    await runner._handle_inbound(chat, m4, "owner@ex.org", is_admin=True)
                    await asyncio.wait_for(turn1_started.wait(), timeout=2.0)
                    m5 = SimpleNamespace(outgoing=False, kind="text", sender_jid="owner@ex.org",
                                         body="should be dropped", attachments=[])
                    await runner._handle_inbound(chat, m5, "owner@ex.org", is_admin=True)
                    await runner._run_command(chat, "stop", "", is_admin=True)
                    await asyncio.sleep(0.05)
                    self.assertEqual(len(prompts), 1)
                    st = runner._state_for(chat.id, True)
                    self.assertEqual(st.pending_texts, [])
                    self.assertTrue(st.interrupted)

                    # Next turn after stop includes the interrupted-turn note so the model ignores the stopped request
                    turn2_done.clear()
                    m6 = SimpleNamespace(outgoing=False, kind="text", sender_jid="owner@ex.org",
                                         body="fresh question", attachments=[])
                    await runner._handle_inbound(chat, m6, "owner@ex.org", is_admin=True)
                    await asyncio.wait_for(turn2_done.wait(), timeout=2.0)
                    await asyncio.sleep(0.05)
                    self.assertIn("stopped the previous turn", prompts[-1])
                    self.assertFalse(st.interrupted)

            asyncio.run(run())
            runner.close()


if __name__ == "__main__":
    unittest.main()
