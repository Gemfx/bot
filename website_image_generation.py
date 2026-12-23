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
        model = os.getenv("GEMINI_IMAGE_MODEL", "gemini-3.1-flash-image").strip() or "gemini-3.1-flash-image"
        response = client.interactions.create(
            model=model,
            input=prompt,
            response_format={
                "type": "image",
                "mime_type": "image/png",
                "aspect_ratio": "16:9",
                "image_size": "1K",
            },
        )

        generated = getattr(response, "output_image", None)
        encoded_data = getattr(generated, "data", None)
        mime_type = getattr(generated, "mime_type", "") or "image/png"

        # Also support SDK responses that expose image content only in model-output steps.
        if not encoded_data:
            for step in getattr(response, "steps", None) or []:
                if getattr(step, "type", "") != "model_output":
                    continue
                for part in getattr(step, "content", None) or []:
                    if getattr(part, "type", "") == "image":
                        encoded_data = getattr(part, "data", None)
                        mime_type = getattr(part, "mime_type", "") or "image/png"
                        if encoded_data:
                            break
                if encoded_data:
                    break

        if not encoded_data or not str(mime_type).lower().startswith("image/"):
            return None
        image_bytes = (
            bytes(encoded_data)
            if isinstance(encoded_data, (bytes, bytearray))
            else base64.b64decode(encoded_data, validate=True)
        )
        with Image.open(io.BytesIO(image_bytes)) as source:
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



def generate_logo_data_uri(title: str, description: str, site_type: str, design_style: str) -> str | None:
    """Generate a clean brand mark as a compact transparent WebP data URI."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None
    try:
        from google import genai
        from PIL import Image
        prompt = (
            "Design an original, professional brand logo symbol for a real business identity. "
            "Create one clear, memorable vector-like emblem with refined geometry, balanced negative "
            "space and a restrained palette. Transparent background. No mockup, no stationery, no "
            "website screenshot, no watermark, no extra decorative objects. Do not render business "
            "name or any text; the website will display the name separately. The logo must remain "
            "recognisable at small navigation-bar sizes. "
            f"Brand name for context: {str(title)[:100]}. "
            f"Business description: {str(description)[:350]}. "
            f"Category: {str(site_type)[:40]}. Art direction: {str(design_style)[:40]}."
        )
        client = genai.Client(api_key=api_key)
        model = os.getenv("GEMINI_IMAGE_MODEL", "gemini-3.1-flash-image").strip() or "gemini-3.1-flash-image"
        response = client.interactions.create(
            model=model,
            input=prompt,
            response_format={"type": "image", "mime_type": "image/png", "aspect_ratio": "1:1", "image_size": "1K"},
        )
        generated = getattr(response, "output_image", None)
        encoded_data = getattr(generated, "data", None)
        mime_type = getattr(generated, "mime_type", "") or "image/png"
        if not encoded_data:
            for step in getattr(response, "steps", None) or []:
                if getattr(step, "type", "") == "model_output":
                    for part in getattr(step, "content", None) or []:
                        if getattr(part, "type", "") == "image":
                            encoded_data = getattr(part, "data", None)
                            mime_type = getattr(part, "mime_type", "") or "image/png"
                            if encoded_data:
                                break
                if encoded_data:
                    break
        if not encoded_data or not str(mime_type).lower().startswith("image/"):
            return None
        raw = bytes(encoded_data) if isinstance(encoded_data, (bytes, bytearray)) else base64.b64decode(encoded_data, validate=True)
        with Image.open(io.BytesIO(raw)) as source:
            source.load()
            image = source.convert("RGBA")
        image.thumbnail((640, 640), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        image.save(output, format="WEBP", quality=88, method=6)
        encoded = base64.b64encode(output.getvalue()).decode("ascii")
        return "data:image/webp;base64," + encoded if len(encoded) <= 650000 else None
    except Exception as exc:
        print(f"[!] Optional AI logo generation failed: {type(exc).__name__}")
        return None
