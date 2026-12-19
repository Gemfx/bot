"""Optional Gemini-powered hero image generation for Mini-App websites."""
import base64
import io
import os


def generate_hero_image_data_uri(title: str, description: str, site_type: str, design_style: str) -> str | None:
    """Return a compressed JPEG data URI, or None when generation is unavailable."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None

    try:
        from google import genai
        from google.genai.types import GenerateContentConfig, ImageConfig
        from PIL import Image

        prompt = (
            "Create a polished, premium-quality website hero photograph. "
            "It must be a realistic commercial photograph, not a website screenshot, "
            "not a collage, and contain no text, letters, logos, watermarks, or UI. "
            f"Business/website name: {str(title)[:100]}. "
            f"Business description: {str(description)[:500]}. "
            f"Business category: {str(site_type)[:40]}. "
            f"Visual direction: {str(design_style)[:40]}. "
            "Compose the subject with clear visual hierarchy and generous negative space, "
            "with professional lighting and an editorial art direction suitable for a "
            "responsive website hero banner."
        )
        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(
            model=os.getenv("GEMINI_IMAGE_MODEL", "gemini-2.5-flash-image").strip() or "gemini-2.5-flash-image",
            contents=prompt,
            config=GenerateContentConfig(
                response_modalities=["TEXT", "IMAGE"],
                image_config=ImageConfig(aspect_ratio="16:9", image_size="1K"),
            ),
        )

        for candidate in getattr(response, "candidates", None) or []:
            content = getattr(candidate, "content", None)
            for part in getattr(content, "parts", None) or []:
                inline_data = getattr(part, "inline_data", None)
                raw_data = getattr(inline_data, "data", None)
                mime_type = getattr(inline_data, "mime_type", "") or ""
                if not isinstance(raw_data, (bytes, bytearray)) or not raw_data:
                    continue
                if mime_type and not mime_type.lower().startswith("image/"):
                    continue

                with Image.open(io.BytesIO(raw_data)) as source:
                    source.load()
                    image = source.convert("RGB")
                image.thumbnail((1600, 900), Image.Resampling.LANCZOS)
                output = io.BytesIO()
                image.save(output, format="JPEG", quality=82, optimize=True)
                encoded = base64.b64encode(output.getvalue()).decode("ascii")
                if len(encoded) <= 3_500_000:
                    return "data:image/jpeg;base64," + encoded
        return None
    except Exception as exc:
        # Do not expose provider errors or credentials to website visitors.
        print(f"[!] Optional AI hero image generation failed: {type(exc).__name__}")
        return None
