import json
import os
import unittest
from unittest.mock import patch

import website_prompt_builder


class WebsitePromptBuilderTests(unittest.TestCase):
    @patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}, clear=False)
    @patch("website_prompt_builder.genai.Client")
    def test_prompt_is_converted_to_existing_builder_schema(self, client_cls):
        client = client_cls.return_value
        client.models.generate_content.return_value.text = json.dumps({
            "title": "Sample Studio",
            "desc": "A creative studio website",
            "type": "agency",
            "items": ["Branding", "Web design"],
            "theme": "gold",
            "design_style": "luxury",
        })

        result = website_prompt_builder.parse_website_prompt(
            "Create a luxury website for a creative studio offering branding and web design."
        )

        self.assertEqual(result["title"], "Sample Studio")
        self.assertEqual(result["type"], "agency")
        self.assertEqual(result["items"], ["Branding", "Web design"])
        self.assertEqual(result["theme"], "gold")
        self.assertEqual(result["design_style"], "luxury")
        client.models.generate_content.assert_called_once()

    @patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}, clear=False)
    @patch("website_prompt_builder.genai.Client")
    def test_unknown_values_are_safely_normalized(self, client_cls):
        client_cls.return_value.models.generate_content.return_value.text = json.dumps({
            "title": "Test",
            "desc": "Test site",
            "type": "made-up-category",
            "items": "not-a-list",
            "theme": "unknown",
            "design_style": "unknown",
            "theme_hex": "not-hex",
        })

        result = website_prompt_builder.parse_website_prompt("Build a small sample website for testing.")

        self.assertEqual(result["type"], "custom")
        self.assertEqual(result["items"], [])
        self.assertEqual(result["theme"], "emerald")
        self.assertEqual(result["design_style"], "modern")
        self.assertEqual(result["theme_hex"], "")

    def test_prompt_over_50000_characters_is_rejected_before_calling_ai(self):
        with self.assertRaises(ValueError):
            website_prompt_builder.parse_website_prompt("x" * 50001)

    def test_short_prompt_is_rejected_before_calling_ai(self):
        with self.assertRaises(ValueError):
            website_prompt_builder.parse_website_prompt("too short")


if __name__ == "__main__":
    unittest.main()
