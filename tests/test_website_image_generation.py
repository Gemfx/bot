import os
import unittest
from unittest.mock import patch

from website_image_generation import generate_hero_image_data_uri


class WebsiteImageGenerationTests(unittest.TestCase):
    def test_generation_is_optional_without_api_key(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False):
            self.assertIsNone(generate_hero_image_data_uri("Demo", "Description", "agency", "modern"))


if __name__ == "__main__":
    unittest.main()
