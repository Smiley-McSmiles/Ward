"""Unit tests for the bridge's model cards, bare/! commands, Markdown help, and persona injection."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from ward.bridge import cards
from ward.bridge.adapters import build_argv, build_prompt
from ward.bridge.commands import parse_command
from ward.bridge.config import BridgeConfig, HarnessConfig
from ward.bridge.runner import BridgeRunner


def _card(cid: str, name: str, base: str, system: str) -> str:
    return (
        'id = "%s"\nname = "%s"\nbase_model_id = "%s"\n\n[params]\nsystem = """\n%s"""\n' % (cid, name, base, system)
    )


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


class _Messaging:
    def __init__(self):
        self._cbs: dict[int, object] = {}
        self.sent: list[tuple[int, str]] = []

    def connect(self, _name, cb):
        self._cbs[len(self._cbs) + 1] = cb
        return len(self._cbs)

    def handler_is_connected(self, hid):
        return hid in self._cbs

    def disconnect(self, hid):
        self._cbs.pop(hid, None)

    async def send_text(self, chat, body, reply_to=None):
        self.sent.append((chat.id, body))


class CardTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self._tmp.name, "models")
        _write(os.path.join(self.root, "admin", "ada.toml"),
               _card("ada", "Ada (Story)", "venice/deepseek-x", "You are {{char}}, talking to {{user}}."))
        _write(os.path.join(self.root, "guest", "dexter.toml"),
               _card("dexter", "Dexter", "Agen/gemma4:latest", "Be Dexter."))
        _write(os.path.join(self.root, "guest", "default.toml"),
               _card("dexter", "Dexter", "Agen/gemma4:latest", "Be Dexter."))
        _write(os.path.join(self.root, "default.toml"), _card("shared", "Shared", "venice/z", ""))

    def tearDown(self):
        self._tmp.cleanup()

    def test_tiers_and_defaults(self):
        admin_ids = [c.id for c in cards.cards_for_role(self.root, "admin")]
        guest_ids = [c.id for c in cards.cards_for_role(self.root, "guest")]
        self.assertEqual(sorted(admin_ids), ["ada", "dexter", "shared"])
        self.assertEqual(guest_ids, ["dexter"])
        self.assertEqual(cards.default_card(self.root, "guest").model, "ollama/Agen/gemma4:latest")
        self.assertEqual(cards.default_card(self.root, "admin").id, "shared")

    def test_model_ids_and_lookup(self):
        dexter = cards.find_card(cards.cards_for_role(self.root, "guest"), "DEX")
        self.assertEqual(dexter.model, "ollama/Agen/gemma4:latest")
        ada = cards.find_card(cards.cards_for_role(self.root, "admin"), "ada")
        self.assertEqual(ada.model, "venice/deepseek-x")
        self.assertIsNone(cards.find_card(cards.cards_for_role(self.root, "guest"), "ada"))

    def test_render_system_placeholders(self):
        ada = cards.find_card(cards.cards_for_role(self.root, "admin"), "ada")
        self.assertEqual(cards.render_system(ada, "woosah@sonder.guru"), "You are Ada, talking to woosah.")


class CommandParseTests(unittest.TestCase):
    def test_bare_commands_need_whole_message(self):
        self.assertEqual(parse_command("model ada", bare=True), ("model", "ada"))
        self.assertEqual(parse_command("Help:", bare=True), ("help", ""))
        self.assertEqual(parse_command("stop", bare=True), ("stop", ""))
        self.assertIsNone(parse_command("help me debug this", bare=True))
        self.assertIsNone(parse_command("model airplanes are cool?", bare=False))
        self.assertIsNone(parse_command("model ada", bare=False))
        self.assertEqual(parse_command("!model ada", bare=False), ("model", "ada"))
        self.assertEqual(parse_command("approve bob@x.org", bare=True), ("accept", "bob@x.org"))

    def test_admin_only_commands_parse_and_runner_refuses_guests(self):
        self.assertEqual(parse_command("!stop"), ("stop", ""))
        self.assertEqual(parse_command("!invite a@b.c"), ("invite", "a@b.c"))


class PromptTests(unittest.TestCase):
    def test_persona_is_injected_before_body(self):
        prompt = build_prompt(7, "woosah@sonder.guru", "hi there", [], "/tmp/s.sock",
                              card_name="Ada", persona="You are Ada.")
        self.assertIn("[Active model card: Ada]\nYou are Ada.\n\nhi there", prompt)

    def test_agent_flag_only_for_opencode(self):
        argv = build_argv(HarnessConfig(name="opencode", kind="opencode"), "sid", "hi", [], agent="xmpp-guest")
        self.assertEqual(argv[argv.index("--agent") + 1], "xmpp-guest")
        claude = build_argv(HarnessConfig(name="claude", kind="claude"), "sid", "hi", [], agent="xmpp-guest")
        self.assertNotIn("--agent", claude)


class RunnerCardTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = os.path.join(self._tmp.name, "models")
        _write(os.path.join(root, "admin", "ada.toml"), _card("ada", "Ada", "venice/deepseek-x", "You are Ada."))
        _write(os.path.join(root, "guest", "dexter.toml"), _card("dexter", "Dexter", "venice/dex", "Be Dexter."))
        self.messaging = _Messaging()
        self.admin_chat = SimpleNamespace(id=1, account_id=1, jid="owner@ex.org", type="chat")
        self.guest_chat = SimpleNamespace(id=2, account_id=1, jid="guest@ex.org", type="chat")
        core = SimpleNamespace(
            messaging=self.messaging,
            accounts=SimpleNamespace(list=lambda: [], get=lambda _id: SimpleNamespace(id=1, jid="bot@ex.org")),
            sessions={}, chats=SimpleNamespace(find=lambda *a: None),
            requests=None, muc=None, pq=SimpleNamespace(available=True), omemo=SimpleNamespace(available=True),
        )
        self.cfg = BridgeConfig(owners=["owner@ex.org"], cards_dir=root,
                                harnesses={"opencode": HarnessConfig(name="opencode", kind="opencode")},
                                guest_agent="xmpp-guest")
        self.runner = BridgeRunner(core, self.cfg, "/tmp/ward-test.sock")

    def tearDown(self):
        self.runner.close()
        self._tmp.cleanup()

    def _run(self, chat, cmd, arg, is_admin):
        asyncio.run(self.runner._run_command(chat, cmd, arg, is_admin=is_admin))
        return self.messaging.sent[-1][1]

    def test_help_is_markdown_with_inline_model_usage(self):
        text = self._run(self.admin_chat, "help", "", True)
        self.assertTrue(text.startswith("## Ward bridge · admin"))
        self.assertIn("| `model <card-id>` |", text)
        self.assertIn("- `ada`: Ada", text)
        self.assertIn("`model ada`", text)

    def test_guest_help_hides_admin_commands_and_cards(self):
        text = self._run(self.guest_chat, "help", "", False)
        self.assertIn("## Ward bridge · guest", text)
        self.assertIn("- `dexter`: Dexter", text)
        self.assertNotIn("- `ada`", text)
        self.assertNotIn("`invite", text)

    def test_guest_model_only_picks_guest_cards(self):
        self.assertIn("No card or allowed model", self._run(self.guest_chat, "model", "ada", False))
        self.assertIn("Model switched to card **Dexter**", self._run(self.guest_chat, "model", "dexter", False))
        self.assertEqual(self.runner.states[2].card.id, "dexter")

    def test_admin_switch_persona_and_reset_to_default(self):
        self.runner.states.clear()
        self._run(self.admin_chat, "model", "ada", True)
        st = self.runner.states[1]
        self.assertEqual(st.model, "venice/deepseek-x")
        self.assertEqual(st.card.name, "Ada")
        self._run(self.admin_chat, "model", "default", True)
        self.assertIsNone(st.card)
        self.assertIn("No default card", self.messaging.sent[-1][1])

    def test_admin_provider_model_clears_card(self):
        self._run(self.admin_chat, "model", "openrouter/deepseek/x", True)
        st = self.runner.states[1]
        self.assertIsNone(st.card)
        self.assertEqual(st.model, "openrouter/deepseek/x")

    def test_clear_and_pending(self):
        from unittest.mock import AsyncMock, patch
        from ward.bridge.adapters import AdapterResult

        self.assertEqual(self._run(self.admin_chat, "pending", "", True), "Nothing is waiting for a decision.")
        self.runner.states.clear()
        st = self.runner._state_for(1, True)
        self.assertEqual(st.nonce, 0)
        with patch("ward.bridge.runner.delete_session", new=AsyncMock(return_value=AdapterResult(0))):
            reply = self._run(self.admin_chat, "clear", "", True)
        self.assertIn("Deleted the OpenCode session", reply)
        self.assertEqual(self.runner.states[1].nonce, 0)


if __name__ == "__main__":
    unittest.main()


class OllamaOptionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._tmp.name, "opencode", "opencode.json")

    def tearDown(self):
        self._tmp.cleanup()

    def _card(self, base: str, extra: str) -> cards.Card:
        root = os.path.join(self._tmp.name, "cards")
        _write(os.path.join(root, "x.toml"),
               'id = "x"\nname = "X"\nbase_model_id = "%s"\n\n[params]\nsystem = "hi"\n%s\n' % (base, extra))
        return cards.find_card(cards.cards_for_role(root, "admin"), "x")

    def test_ollama_card_writes_think_context_and_options_and_keeps_other_keys(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump({"mcp": {"ward": {"enabled": True}}}, fh)
        card = self._card("gemma4:26b", "think = false\nnum_ctx = 32768\ntemperature = 1.0\ntop_k = 64")
        self.assertTrue(cards.write_opencode_config(card, self.path))
        with open(self.path, encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(data["mcp"], {"ward": {"enabled": True}})
        model = data["providers"]["ollama"]["models"]["gemma4:26b"]
        self.assertEqual(model["limit"]["context"], 32768)
        self.assertEqual(model["body"]["think"], False)
        self.assertEqual(model["capabilities"]["reasoning"]["supported"], False)
        self.assertEqual(model["body"]["options"], {"temperature": 1.0, "top_k": 64})

    def test_think_on_clears_the_override(self):
        card = self._card("gemma4:26b", "think = true")
        cards.write_opencode_config(card, self.path)
        cards.write_opencode_config(self._card("gemma4:26b", "think = false"), self.path)
        cards.write_opencode_config(card, self.path)
        with open(self.path, encoding="utf-8") as fh:
            model = json.load(fh)["providers"]["ollama"]["models"]["gemma4:26b"]
        self.assertNotIn("think", model.get("body", {}))
        self.assertEqual(model["capabilities"]["reasoning"]["supported"], True)

    def test_cloud_card_writes_nothing(self):
        card = self._card("venice/deepseek-x", "think = false\ntemperature = 1.0")
        self.assertFalse(cards.write_opencode_config(card, self.path))
        self.assertFalse(os.path.exists(self.path))

    def test_unparseable_config_is_left_alone(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write('{ // a jsonc comment\n}')
        card = self._card("gemma4:26b", "temperature = 1.0")
        with self.assertRaises(ValueError):
            cards.write_opencode_config(card, self.path)
        with open(self.path, encoding="utf-8") as fh:
            self.assertIn("jsonc comment", fh.read())


class SessionPersistenceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self._tmp.name, "models")
        _write(os.path.join(self.root, "admin", "ada.toml"), _card("ada", "Ada", "venice/deepseek-x", "You are Ada."))
        self.state_dir = os.path.join(self._tmp.name, "state")
        os.makedirs(self.state_dir)
        self.sock_path = os.path.join(self.state_dir, "ward.sock")
        self.messaging = _Messaging()
        self.admin_chat = SimpleNamespace(id=1, account_id=1, jid="owner@ex.org", type="chat")
        self.core = SimpleNamespace(
            messaging=self.messaging,
            accounts=SimpleNamespace(list=lambda: [], get=lambda _id: SimpleNamespace(id=1, jid="bot@ex.org")),
            sessions={}, chats=SimpleNamespace(find=lambda *a: None),
            requests=None, muc=None, pq=SimpleNamespace(available=True), omemo=SimpleNamespace(available=True),
        )
        self.cfg = BridgeConfig(
            owners=["owner@ex.org"],
            cards_dir=self.root,
            workdir=os.path.join(self._tmp.name, "workspaces"),
            harnesses={
                "opencode": HarnessConfig(name="opencode", kind="opencode"),
                "claude": HarnessConfig(name="claude", kind="claude"),
            },
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_card_and_thinking_persist_across_runner_restart(self):
        r1 = BridgeRunner(self.core, self.cfg, self.sock_path)
        asyncio.run(r1._run_command(self.admin_chat, "model", "ada", is_admin=True))
        asyncio.run(r1._run_command(self.admin_chat, "thinking", "high", is_admin=True))
        r1.close()

        r2 = BridgeRunner(self.core, self.cfg, self.sock_path)
        st = r2._state_for(1, True)
        self.assertIsNotNone(st.card)
        self.assertEqual(st.card.id, "ada")
        self.assertEqual(st.thinking, "high")
        r2.close()

    def test_opencode_clear_deletes_session_and_keeps_nonce_zero(self):
        from unittest.mock import AsyncMock, patch
        from ward.bridge.adapters import AdapterResult, derive_session_id

        r = BridgeRunner(self.core, self.cfg, self.sock_path)
        expected_sid = derive_session_id("bot@ex.org", "owner@ex.org", "opencode", "1", 0)
        with patch("ward.bridge.runner.delete_session", new=AsyncMock(return_value=AdapterResult(0))) as m:
            asyncio.run(r._run_command(self.admin_chat, "clear", "", is_admin=True))
        m.assert_awaited_once()
        self.assertEqual(m.call_args[0][1], expected_sid)
        self.assertEqual(r.states[1].nonce, 0)
        self.assertIn("Deleted the OpenCode session", self.messaging.sent[-1][1])
        r.close()


class ProviderAndHarnessTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = os.path.join(self._tmp.name, "models")
        _write(os.path.join(root, "admin", "ada.toml"), _card("ada", "Ada", "venice/deepseek-x", "You are Ada."))
        _write(os.path.join(root, "admin", "default.toml"), _card("default", "Default", "openrouter/claude-haiku", ""))
        self.messaging = _Messaging()
        self.admin_chat = SimpleNamespace(id=1, account_id=1, jid="owner@ex.org", type="chat")
        self.guest_chat = SimpleNamespace(id=2, account_id=1, jid="guest@ex.org", type="chat")
        core = SimpleNamespace(
            messaging=self.messaging,
            accounts=SimpleNamespace(list=lambda: [], get=lambda _id: SimpleNamespace(id=1, jid="bot@ex.org")),
            sessions={}, chats=SimpleNamespace(find=lambda *a: None),
            requests=None, muc=None, pq=SimpleNamespace(available=True), omemo=SimpleNamespace(available=True),
        )
        self.cfg = BridgeConfig(
            owners=["owner@ex.org"],
            cards_dir=root,
            harnesses={
                "opencode": HarnessConfig(name="opencode", kind="opencode"),
                "agy": HarnessConfig(name="agy", kind="antigravity"),
            },
        )
        self.runner = BridgeRunner(core, self.cfg, "/tmp/ward-test-prov.sock")

    def tearDown(self):
        self.runner.close()
        self._tmp.cleanup()

    def test_harness_list_and_switch(self):
        asyncio.run(self.runner._run_command(self.admin_chat, "harness", "list", is_admin=True))
        out = self.messaging.sent[-1][1]
        self.assertIn("Active harness: `opencode`", out)
        self.assertIn("`agy`", out)
        asyncio.run(self.runner._run_command(self.admin_chat, "harness", "agy", is_admin=True))
        self.assertEqual(self.runner.states[1].harness, "agy")

    def test_provider_list_and_switch(self):
        asyncio.run(self.runner._run_command(self.admin_chat, "provider", "", is_admin=True))
        self.assertIn("Active provider: `openrouter`", self.messaging.sent[-1][1])
        asyncio.run(self.runner._run_command(self.admin_chat, "provider", "list", is_admin=True))
        self.assertIn("`venice`", self.messaging.sent[-1][1])
        self.assertIn("`opencode`", self.messaging.sent[-1][1])

        asyncio.run(self.runner._run_command(self.admin_chat, "provider", "venice", is_admin=True))
        self.assertEqual(self.runner.states[1].model, "venice/deepseek-x")
        self.assertEqual(self.runner.states[1].card.id, "ada")

        asyncio.run(self.runner._run_command(self.admin_chat, "provider", "opencode", is_admin=True))
        self.assertEqual(self.runner.states[1].provider, "opencode")
        self.assertEqual(self.runner.states[1].model, "")
        asyncio.run(self.runner._run_command(self.admin_chat, "model", "big-pickle", is_admin=True))
        self.assertEqual(self.runner.states[1].model, "opencode/big-pickle")

    def test_guest_cannot_run_provider(self):
        msg = SimpleNamespace(outgoing=False, kind="text", sender_jid="guest@ex.org",
                              body="provider venice", attachments=[])
        asyncio.run(self.runner._handle_inbound(self.guest_chat, msg, "guest@ex.org", is_admin=False))
        self.assertEqual(self.messaging.sent[-1], (2, "Permission denied: admin only."))
