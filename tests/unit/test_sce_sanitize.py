"""Unit tests for SCE envelope XML 1.0 sanitization."""

from __future__ import annotations

import unittest
from xml.etree import ElementTree as ET

from ward.core import stanzas
from ward.core.omemo import sce


class SceSanitizeTests(unittest.TestCase):
    def test_control_chars_and_ansi_are_stripped_before_serialize(self):
        body = ET.Element("{%s}body" % stanzas.NS_CLIENT)
        body.text = "hello \x1b[31mred\x1b[0m\x00\x07\nworld\t!"
        raw = sce.build([body], "bot@sonder.guru", "woosah@sonder.guru")
        content, _ = sce.parse(raw, "woosah@sonder.guru", "bot@sonder.guru")
        self.assertEqual(content[0].text, "hello [31mred[0m\nworld\t!")


if __name__ == "__main__":
    unittest.main()
