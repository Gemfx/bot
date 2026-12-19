import os
import unittest
from unittest.mock import patch

from website_image_generation import generate_hero_image_data_uri


class WebsiteImageGenerationTests(unittest.TestCase):
    def test_generation_is_optional_without_api_key(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False):
            self.assertIsNone(generate_hero_image_data_uri("Demo", "Description", "agency", "modern"))

    def test_generation_failure_falls_back_without_raising(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}, clear=False):
            with patch("website_image_generation.genai.Client", side_effect=RuntimeError("provider unavailable"), create=True):
                # Importing the optional SDK is deferred until generation is requested.
                result = generate_hero_image_data_uri("Demo", "Description", "agency", "modern")
                self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
