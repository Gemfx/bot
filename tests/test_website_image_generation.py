import base64
import io
import os
import sys
import types
import unittest
from unittest.mock import patch

from PIL import Image

from website_image_generation import generate_hero_image_data_uri


def make_png():
    output = io.BytesIO()
    Image.new("RGB", (64, 36), "navy").save(output, format="PNG")
    return output.getvalue()


class WebsiteImageGenerationTests(unittest.TestCase):
    def _install_fake_genai(self, response):
        fake_genai = types.SimpleNamespace(
            Client=lambda **kwargs: types.SimpleNamespace(
                models=types.SimpleNamespace(
                    generate_content=lambda **call_kwargs: response
                )
            )
        )
        fake_google = types.ModuleType("google")
        fake_google.genai = fake_genai
        fake_types = types.ModuleType("google.genai.types")
        fake_types.GenerateContentConfig = lambda **kwargs: kwargs
        fake_types.ImageConfig = lambda **kwargs: kwargs
        return patch.dict(sys.modules, {
            "google": fake_google,
            "google.genai": fake_genai,
            "google.genai.types": fake_types,
        })

    def test_generation_is_optional_without_api_key(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False):
            self.assertIsNone(generate_hero_image_data_uri("Demo", "Description", "agency", "modern"))

    def test_valid_image_is_returned_as_jpeg_data_uri(self):
        part = types.SimpleNamespace(inline_data=types.SimpleNamespace(data=make_png(), mime_type="image/png"))
        response = types.SimpleNamespace(candidates=[types.SimpleNamespace(content=types.SimpleNamespace(parts=[part]))])
        with self._install_fake_genai(response), patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            result = generate_hero_image_data_uri("Demo", "Description", "agency", "modern")
        self.assertTrue(result.startswith("data:image/jpeg;base64,"))
        decoded = base64.b64decode(result.split(",", 1)[1], validate=True)
        self.assertEqual(Image.open(io.BytesIO(decoded)).format, "JPEG")

    def test_empty_provider_response_returns_none(self):
        response = types.SimpleNamespace(candidates=[])
        with self._install_fake_genai(response), patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            self.assertIsNone(generate_hero_image_data_uri("Demo", "Description", "agency", "modern"))

    def test_non_image_part_is_ignored(self):
        part = types.SimpleNamespace(inline_data=types.SimpleNamespace(data=b"not-an-image", mime_type="text/plain"))
        response = types.SimpleNamespace(candidates=[types.SimpleNamespace(content=types.SimpleNamespace(parts=[part]))])
        with self._install_fake_genai(response), patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            self.assertIsNone(generate_hero_image_data_uri("Demo", "Description", "agency", "modern"))


if __name__ == "__main__":
    unittest.main()
