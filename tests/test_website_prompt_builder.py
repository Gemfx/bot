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
            "audience": "Growing small businesses",
            "primary_goal": "Generate qualified enquiries",
            "pages": [
                {"name": "Home", "purpose": "Introduce the studio", "sections": ["Hero", "Services"]},
                {"name": "Work", "purpose": "Showcase projects", "sections": ["Case studies"]},
            ],
            "features": [
                {"name": "Project gallery", "details": "Filterable case studies", "kind": "content"},
                {"name": "Contact form", "details": "Send enquiries", "kind": "form"},
            ],
            "assets_needed": ["Logo", "Project images"],
            "content_requirements": ["Project descriptions"],
            "user_flows": ["Visitor reviews work and submits an enquiry"],
            "navigation": ["Home", "Work", "Contact"],
            "theme": "gold",
            "design_style": "luxury",
            "about_text": "We help growing businesses build clear brands.",
            "contact_details": {
                "email": "hello@example.com",
                "phone": "+2348000000000",
                "social_links": ["https://instagram.com/example"]
            },
            "forms_requested": False,
        })

        result = website_prompt_builder.parse_website_prompt(
            "Create a luxury website for a creative studio offering branding and web design."
        )

        self.assertEqual(result["title"], "Sample Studio")
        self.assertEqual(result["type"], "agency")
        self.assertEqual(result["items"], ["Branding", "Web design"])
        self.assertEqual(result["audience"], "Growing small businesses")
        self.assertEqual([page["name"] for page in result["pages"]], ["Home", "Work"])
        self.assertEqual(result["features"][1]["kind"], "form")
        self.assertEqual(result["assets_needed"], ["Logo", "Project images"])
        self.assertEqual(result["navigation"], ["Home", "Work", "Contact"])
        self.assertEqual(result["theme"], "gold")
        self.assertEqual(result["design_style"], "luxury")
        self.assertEqual(result["about_text"], "We help growing businesses build clear brands.")
        self.assertEqual(result["contact_details"]["email"], "hello@example.com")
        self.assertEqual(result["contact_details"]["phone"], "+2348000000000")
        self.assertEqual(result["contact_details"]["social_links"], ["https://instagram.com/example"])
        self.assertFalse(result["forms_requested"])
        client.models.generate_content.assert_called_once()

    @patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}, clear=False)
    @patch("website_prompt_builder.genai.Client")
    def test_unknown_values_are_safely_normalized(self, client_cls):
        client_cls.return_value.models.generate_content.return_value.text = json.dumps({
            "title": "Test",
            "desc": "Test site",
            "type": "made-up-category",
            "items": "not-a-list",
            "pages": [{"name": "Home"}, {"name": "home"}, {"name": ""}, "About"],
            "features": [{"name": "Search", "kind": "unexpected"}, {"name": "Search"}],
            "assets_needed": ["Logo", 4, "Logo"],
            "theme": "unknown",
            "design_style": "unknown",
            "theme_hex": "not-hex",
        })

        result = website_prompt_builder.parse_website_prompt("Build a small sample website for testing.")

        self.assertEqual(result["type"], "custom")
        self.assertEqual(result["items"], [])
        self.assertEqual(result["pages"], [{"name": "Home", "purpose": "", "sections": [], "content_blocks": []}, {"name": "About", "purpose": "", "sections": [], "content_blocks": []}])
        self.assertEqual(result["features"], [{"name": "Search", "details": "", "kind": "feature"}])
        self.assertEqual(result["assets_needed"], ["Logo"])
        self.assertEqual(result["theme"], "slate")
        self.assertEqual(result["design_style"], "modern")
        self.assertEqual(result["theme_hex"], "")

    @patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}, clear=False)
    @patch("website_prompt_builder.genai.Client")
    def test_page_specific_content_blocks_and_design_system_are_preserved(self, client_cls):
        client_cls.return_value.models.generate_content.return_value.text = json.dumps({
            "title": "SMM Connect",
            "desc": "Social media services for growing brands.",
            "type": "agency",
            "pages": [
                {
                    "name": "Home",
                    "purpose": "Introduce the studio",
                    "content_blocks": [
                        {
                            "heading": "Content that earns attention",
                            "body": "We plan and create content for social channels.",
                            "layout": "feature_list",
                            "image_brief": "Editorial photograph of a content production session",
                            "items": [{"title": "Content strategy", "description": "Channel planning and calendars"}],
                        }
                    ],
                },
                {"name": "Services", "purpose": "Explore social media services", "content_blocks": [
                    {"heading": "Our services", "body": "Service descriptions", "layout": "process", "items": []}
                ]},
            ],
            "design_system": {
                "layout": "editorial",
                "palette": {"accent": "#176B55", "background": "#F5F1E8", "text": "#202522"},
                "heading_font": "serif",
                "body_font": "sans",
            },
        })
        result = website_prompt_builder.parse_website_prompt("Create an original social media agency website with dedicated pages.")
        self.assertEqual(result["pages"][0]["content_blocks"][0]["layout"], "feature_list")
        self.assertEqual(result["pages"][0]["content_blocks"][0]["items"][0]["title"], "Content strategy")
        self.assertEqual(result["design_system"]["layout"], "editorial")
        self.assertEqual(result["design_system"]["palette"]["accent"], "#176B55")
        self.assertEqual(result["design_system"]["heading_font"], "serif")

    def test_prompt_over_50000_characters_is_rejected_before_calling_ai(self):
        with self.assertRaises(ValueError):
            website_prompt_builder.parse_website_prompt("x" * 50001)

    def test_short_prompt_is_rejected_before_calling_ai(self):
        with self.assertRaises(ValueError):
            website_prompt_builder.parse_website_prompt("too short")


if __name__ == "__main__":
    unittest.main()
