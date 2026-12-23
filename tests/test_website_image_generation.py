import base64
import io
import os
import sys
import types
import unittest
from unittest.mock import patch

from PIL import Image

from website_image_generation import generate_hero_image_data_uri, generate_logo_data_uri


def make_png():
    output = io.BytesIO()
    Image.new("RGB", (64, 36), "navy").save(output, format="PNG")
    return output.getvalue()


class WebsiteImageGenerationTests(unittest.TestCase):
    def _install_fake_genai(self, response):
        calls = []
        fake_genai = types.SimpleNamespace(
            Client=lambda **kwargs: types.SimpleNamespace(
                interactions=types.SimpleNamespace(
                    create=lambda **call_kwargs: (calls.append(call_kwargs), response)[1]
                )
            )
        )
        fake_google = types.ModuleType("google")
        fake_google.genai = fake_genai
        return patch.dict(sys.modules, {"google": fake_google}), calls

    def test_generation_is_optional_without_api_key(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False):
            self.assertIsNone(generate_hero_image_data_uri("Demo", "Description", "agency", "modern"))

    def test_logo_generation_is_optional_without_api_key(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False):
            self.assertIsNone(generate_logo_data_uri("Demo", "Description", "agency", "luxury"))

    def test_logo_generation_returns_transparent_webp_data_uri(self):
        output = io.BytesIO()
        Image.new("RGBA", (64, 64), (20, 120, 80, 180)).save(output, format="PNG")
        image_data = base64.b64encode(output.getvalue()).decode("ascii")
        response = types.SimpleNamespace(output_image=types.SimpleNamespace(data=image_data, mime_type="image/png"))
        fake_modules, calls = self._install_fake_genai(response)
        with fake_modules, patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            result = generate_logo_data_uri("Demo", "Description", "agency", "luxury")
        self.assertTrue(result.startswith("data:image/webp;base64,"))
        decoded = base64.b64decode(result.split(",", 1)[1], validate=True)
        self.assertEqual(Image.open(io.BytesIO(decoded)).format, "WEBP")
        self.assertEqual(calls[0]["response_format"]["aspect_ratio"], "1:1")

    def test_interactions_api_image_is_returned_as_jpeg_data_uri(self):
        image_data = base64.b64encode(make_png()).decode("ascii")
        response = types.SimpleNamespace(output_image=types.SimpleNamespace(data=image_data, mime_type="image/png"))
        fake_modules, calls = self._install_fake_genai(response)
        with fake_modules, patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            result = generate_hero_image_data_uri("Demo", "Description", "agency", "modern")
        self.assertTrue(result.startswith("data:image/jpeg;base64,"))
        decoded = base64.b64decode(result.split(",", 1)[1], validate=True)
        self.assertEqual(Image.open(io.BytesIO(decoded)).format, "JPEG")
        self.assertEqual(calls[0]["model"], "gemini-3.1-flash-image")
        self.assertEqual(calls[0]["response_format"]["aspect_ratio"], "16:9")

    def test_model_output_step_image_is_supported(self):
        image_data = base64.b64encode(make_png()).decode("ascii")
        part = types.SimpleNamespace(type="image", data=image_data, mime_type="image/png")
        step = types.SimpleNamespace(type="model_output", content=[part])
        response = types.SimpleNamespace(output_image=None, steps=[step])
        fake_modules, _ = self._install_fake_genai(response)
        with fake_modules, patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            result = generate_hero_image_data_uri("Demo", "Description", "agency", "modern")
        self.assertTrue(result.startswith("data:image/jpeg;base64,"))

    def test_empty_provider_response_returns_none(self):
        response = types.SimpleNamespace(output_image=None, steps=[])
        fake_modules, _ = self._install_fake_genai(response)
        with fake_modules, patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            self.assertIsNone(generate_hero_image_data_uri("Demo", "Description", "agency", "modern"))

    def test_non_image_part_is_ignored(self):
        response = types.SimpleNamespace(
            output_image=types.SimpleNamespace(data=base64.b64encode(b"not-an-image").decode("ascii"), mime_type="text/plain"),
            steps=[],
        )
        fake_modules, _ = self._install_fake_genai(response)
        with fake_modules, patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            self.assertIsNone(generate_hero_image_data_uri("Demo", "Description", "agency", "modern"))


if __name__ == "__main__":
    unittest.main()
