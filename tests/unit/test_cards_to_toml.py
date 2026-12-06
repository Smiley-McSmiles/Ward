"""The JSON-to-TOML card converter must keep persona text exactly, including quotes, backslashes and newlines."""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest

from ward.bridge import cards

_TOOL = os.path.join(os.path.dirname(__file__), "..", "..", "tools", "cards_to_toml.py")


def _load_tool():
    spec = importlib.util.spec_from_file_location("cards_to_toml", _TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ConvertTests(unittest.TestCase):
    def test_round_trip_keeps_persona_text(self):
        tricky = 'Say "hi" then \\n literally.\nLine two with """triple""" quotes and a trailing "'
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src", "admin")
            os.makedirs(src)
            with open(os.path.join(src, "tricky.json"), "w", encoding="utf-8") as fh:
                json.dump({"id": "tricky", "name": "Tricky", "base_model_id": "venice/x",
                           "params": {"system": tricky}}, fh)
            dst = os.path.join(tmp, "dst")
            _load_tool().convert(os.path.join(tmp, "src"), dst)
            card = cards.find_card(cards.cards_for_role(dst, "admin"), "tricky")
            self.assertIsNotNone(card)
            self.assertEqual(card.system, tricky)
            self.assertEqual(card.model, "venice/x")

    def test_ollama_settings_survive_conversion(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src", "guest")
            os.makedirs(src)
            with open(os.path.join(src, "dr.json"), "w", encoding="utf-8") as fh:
                json.dump({"id": "dr", "name": "Dr", "base_model_id": "gemma4:26b",
                           "params": {"system": "s", "think": False, "num_ctx": 32768,
                                      "temperature": 1, "top_k": 64, "top_p": 0.95}}, fh)
            dst = os.path.join(tmp, "dst")
            _load_tool().convert(os.path.join(tmp, "src"), dst)
            card = cards.find_card(cards.cards_for_role(dst, "guest"), "dr")
            self.assertEqual(card.model, "ollama/gemma4:26b")
            self.assertIs(card.think, False)
            self.assertEqual(card.num_ctx, 32768)
            self.assertEqual(card.options, {"temperature": 1.0, "top_k": 64, "top_p": 0.95})


if __name__ == "__main__":
    unittest.main()
