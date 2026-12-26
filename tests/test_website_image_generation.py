import base64
import io
import os
import sys
import types
import unittest
from unittest.mock import patch

from PIL import Image

from website_image_generation import (
    generate_hero_image_data_uri,
    generate_logo_asset,
    generate_logo_data_uri,
)


def make_png(rgba=True):
    output = io.BytesIO()
    if rgba:
        Image.new("RGBA", (64, 64), (20, 120, 80, 180)).save(output, format="PNG")
    else:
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
            ),
            types=types.SimpleNamespace(
                HttpOptions=lambda **kwargs: kwargs,
                HttpRetryOptions=lambda **kwargs: kwargs,
            ),
        )
        fake_google = types.ModuleType("google")
        fake_genai_module = types.ModuleType("google.genai")
        fake_genai_module.Client = fake_genai.Client
        fake_genai_module.types = fake_genai.types
        fake_google.genai = fake_genai_module
        return patch.dict(sys.modules, {"google": fake_google, "google.genai": fake_genai_module}), calls

    def test_logo_generation_requires_api_key(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False):
            with self.assertRaisesRegex(RuntimeError, "GEMINI_API_KEY"):
                generate_logo_asset("Demo")

    def test_logo_generation_returns_valid_png_and_full_brand_prompt(self):
        encoded = base64.b64encode(make_png()).decode("ascii")
        response = types.SimpleNamespace(
            output_image=types.SimpleNamespace(data=encoded, mime_type="image/png"),
            steps=[],
            id="interaction-123",
        )
        fake_modules, calls = self._install_fake_genai(response)
        with fake_modules, patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            result = generate_logo_asset(
                brand_name="Demo",
                tagline="Built with care",
                industry="Fashion",
                description="Premium streetwear label",
                style="luxury",
                colours="navy and gold",
                symbol_preferences="interlocking hands",
                instructions="Keep the symbol simple",
            )
        self.assertTrue(result["data_uri"].startswith("data:image/png;base64,"))
        decoded = base64.b64decode(result["data_uri"].split(",", 1)[1], validate=True)
        self.assertEqual(Image.open(io.BytesIO(decoded)).format, "PNG")
        self.assertTrue(result["has_transparency"])
        self.assertEqual(result["interaction_id"], "interaction-123")
        self.assertEqual(calls[0]["model"], "gemini-3.1-flash-image")
        self.assertEqual(calls[0]["response_format"]["aspect_ratio"], "1:1")
        self.assertEqual(calls[0]["response_format"]["image_size"], "2K")
        self.assertTrue(result["favicon_data_uri"].startswith("data:image/png;base64,"))
        for phrase in ("Demo", "Built with care", "Fashion", "Premium streetwear", "luxury", "navy and gold", "interlocking hands"):
            self.assertIn(phrase, calls[0]["input"])

    def test_logo_provider_rejection_is_written_to_logs_with_safe_details(self):
        class FakeBadRequestError(Exception):
            status_code = 400

        def reject_request(**kwargs):
            raise FakeBadRequestError("Invalid response_format for this model; key=test-key")

        fake_genai = types.SimpleNamespace(
            Client=lambda **kwargs: types.SimpleNamespace(
                interactions=types.SimpleNamespace(create=reject_request)
            )
        )
        fake_google = types.ModuleType("google")
        fake_google.genai = fake_genai
        with patch.dict(sys.modules, {"google": fake_google}), patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with self.assertLogs("website_image_generation", level="ERROR") as captured:
                with self.assertRaisesRegex(RuntimeError, "BadRequestError, HTTP 400"):
                    generate_logo_asset("Demo")
        output = "\n".join(captured.output)
        self.assertIn("Invalid response_format for this model", output)
        self.assertIn("status=400", output)
        self.assertIn("[REDACTED]", output)
        self.assertNotIn("key=test-key", output)

    def test_logo_generation_supports_revision_continuation(self):
        encoded = base64.b64encode(make_png()).decode("ascii")
        response = types.SimpleNamespace(
            output_image=types.SimpleNamespace(data=encoded, mime_type="image/png"),
            steps=[],
            id="interaction-next",
        )
        fake_modules, calls = self._install_fake_genai(response)
        with fake_modules, patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            generate_logo_asset("Demo", revision="Make the symbol simpler", previous_interaction_id="interaction-prev")
        self.assertEqual(calls[0]["previous_interaction_id"], "interaction-prev")
        self.assertIn("Make the symbol simpler", calls[0]["input"])

    def test_logo_generation_reads_model_output_step_when_output_image_missing(self):
        encoded = base64.b64encode(make_png()).decode("ascii")
        part = types.SimpleNamespace(type="image", data=encoded, mime_type="image/png")
        step = types.SimpleNamespace(type="model_output", content=[part])
        response = types.SimpleNamespace(output_image=None, steps=[step], id="step-response")
        fake_modules, _ = self._install_fake_genai(response)
        with fake_modules, patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            result = generate_logo_asset("Demo")
        self.assertTrue(result["data_uri"].startswith("data:image/png;base64,"))

    def test_empty_logo_response_raises_actionable_error(self):
        response = types.SimpleNamespace(output_image=None, steps=[], id="empty")
        fake_modules, _ = self._install_fake_genai(response)
        with fake_modules, patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            with self.assertRaisesRegex(RuntimeError, "no usable image"):
                generate_logo_asset("Demo")

    def test_legacy_logo_helper_still_returns_png_data_uri(self):
        encoded = base64.b64encode(make_png()).decode("ascii")
        response = types.SimpleNamespace(
            output_image=types.SimpleNamespace(data=encoded, mime_type="image/png"),
            steps=[],
            id="legacy",
        )
        fake_modules, _ = self._install_fake_genai(response)
        with fake_modules, patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            result = generate_logo_data_uri("Demo", "Description", "agency", "luxury")
        self.assertTrue(result.startswith("data:image/png;base64,"))

    def test_hero_image_generation_requires_credentials(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False):
            with self.assertRaisesRegex(RuntimeError, "GEMINI_API_KEY"):
                generate_hero_image_data_uri("Demo", "Description", "agency", "modern")

    def test_hero_image_generation_remains_supported(self):
        encoded = base64.b64encode(make_png(False)).decode("ascii")
        response = types.SimpleNamespace(
            output_image=types.SimpleNamespace(data=encoded, mime_type="image/png"),
            steps=[],
        )
        fake_modules, calls = self._install_fake_genai(response)
        with fake_modules, patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}):
            result = generate_hero_image_data_uri("Demo", "Description", "agency", "modern")
        self.assertEqual(calls[0]["response_format"]["mime_type"], "image/jpeg")
        self.assertTrue(result.startswith("data:image/jpeg;base64,"))


if __name__ == "__main__":
    unittest.main()
