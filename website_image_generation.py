"""Gemini-backed image generation for website assets and brand logos."""
import base64
import io
import logging
import os


logger = logging.getLogger(__name__)


def _image_bytes_from_interaction(response):
    generated = getattr(response, "output_image", None)
    encoded_data = getattr(generated, "data", None)
    mime_type = getattr(generated, "mime_type", "") or "image/png"
    if not encoded_data:
        for step in getattr(response, "steps", None) or []:
            if getattr(step, "type", "") != "model_output":
                continue
            for part in getattr(step, "content", None) or []:
                if getattr(part, "type", "") == "image" and getattr(part, "data", None):
                    encoded_data = part.data
                    mime_type = getattr(part, "mime_type", "") or "image/png"
                    break
            if encoded_data:
                break
    if not encoded_data or not str(mime_type).lower().startswith("image/"):
        raise RuntimeError("Gemini returned no usable image. Please try a different design instruction.")
    try:
        raw = bytes(encoded_data) if isinstance(encoded_data, (bytes, bytearray)) else base64.b64decode(encoded_data, validate=True)
    except Exception as exc:
        raise RuntimeError("Gemini returned an invalid image payload.") from exc
    return raw, mime_type


def generate_logo_asset(
    brand_name: str,
    tagline: str = "",
    industry: str = "",
    description: str = "",
    style: str = "modern",
    colours: str = "",
    symbol_preferences: str = "",
    instructions: str = "",
    revision: str = "",
    previous_interaction_id: str = "",
) -> dict:
    """Generate a real logo image and return PNG data URI plus provider interaction ID."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("AI logo generation is not configured. Add GEMINI_API_KEY to the Render environment variables and redeploy.")
    from google import genai
    from google.genai import types
    from PIL import Image

    brand_name = str(brand_name or "").strip()
    if not brand_name:
        raise ValueError("Enter the brand or company name before generating a logo.")
    style = str(style or "modern").strip()
    prompt = (
        "Create one original, production-ready brand logo for the business described below. "
        "This is a LOGO DESIGN asset, not a mockup, photograph, poster, business card, storefront, "
        "website screenshot, moodboard, or collage. Output a single centered logo composition on a "
        "genuinely transparent background. Use clean, deliberate vector-like shapes, precise edges, "
        "balanced spacing, strong silhouette, restrained professional craft, and excellent legibility "
        "at small sizes. Do not add borders, shadows, 3D effects, watermarks, sample labels, or extra objects. "
        "If a wordmark is appropriate, spell the supplied brand name exactly; include the supplied tagline only when it remains clean and legible; do not invent other text. "
        f"Brand name: {brand_name[:120]}. "
        f"Tagline: {str(tagline)[:180] or 'Not supplied'}. "
        f"Industry: {str(industry)[:120] or 'Not supplied'}. "
        f"Brand description: {str(description)[:900] or 'Not supplied'}. "
        f"Requested logo style: {style[:50]}. "
        f"Preferred colours: {str(colours)[:180] or 'Choose a suitable restrained palette'}. "
        f"Symbol/icon direction: {str(symbol_preferences)[:300] or 'Choose a distinctive symbol if appropriate'}. "
        f"Additional instructions: {str(instructions)[:700] or 'Use professional brand-design judgement'}. "
        "Avoid generic clip-art and stock-logo clichés. Make the concept distinctive to this brand."
    )
    if revision:
        prompt += (
            "\n\nREVISION REQUEST: " + str(revision)[:700]
            + ". Preserve the core brand identity and improve only what this instruction requests."
        )
    # Bound the provider request itself. asyncio.wait_for() around a worker thread
    # cannot stop the synchronous SDK call, so enforce the transport timeout here.
    # Disable SDK retries for this expensive operation: a 429 Retry-After can otherwise
    # make the SDK sleep far longer than the Telegram handler's own timeout.
    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=105_000,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    model = os.getenv("GEMINI_IMAGE_MODEL", "gemini-3.1-flash-image").strip() or "gemini-3.1-flash-image"
    kwargs = {
        "model": model,
        "input": prompt,
        "response_format": {
            "type": "image",
            "mime_type": "image/png",
            "aspect_ratio": "1:1",
            "image_size": "2K",
        },
    }
    if previous_interaction_id:
        kwargs["previous_interaction_id"] = previous_interaction_id
    try:
        response = client.interactions.create(**kwargs)
    except Exception as first_exc:
        # Some Gemini model/API combinations reject optional image response
        # formatting even though the model supports native image generation.
        # Retry only a 400-style request validation failure with the minimal,
        # documented text-to-image request. Do not retry quota/auth/server errors.
        first_message = str(first_exc).strip() or repr(first_exc)
        first_status = (
            getattr(first_exc, "status_code", None)
            or getattr(first_exc, "status", None)
            or getattr(first_exc, "code", None)
        )
        is_bad_request = (
            type(first_exc).__name__.lower() in {"badrequesterror", "invalidargument"}
            or str(first_status) == "400"
            or "400" in first_message
            or "invalid_argument" in first_message.lower()
        )
        if is_bad_request:
            fallback_kwargs = {"model": model, "input": prompt}
            if previous_interaction_id:
                fallback_kwargs["previous_interaction_id"] = previous_interaction_id
            try:
                logger.warning(
                    "[Gemini logo generation] optional response_format rejected; "
                    "retrying minimal image request: model=%s",
                    model,
                )
                response = client.interactions.create(**fallback_kwargs)
            except Exception as fallback_exc:
                first_exc = fallback_exc

        if "response" not in locals():
            # Keep credentials out of logs while preserving the provider's
            # actionable validation detail for diagnosis.
            provider_message = str(first_exc).strip() or repr(first_exc)
            if api_key:
                provider_message = provider_message.replace(api_key, "[REDACTED]")
            provider_message = provider_message[:3000]
            status_code = (
                getattr(first_exc, "status_code", None)
                or getattr(first_exc, "status", None)
                or getattr(first_exc, "code", None)
                or first_status
            )
            logger.error(
                "[Gemini logo generation] request rejected: model=%s status=%s "
                "exception=%s provider_message=%s",
                model,
                status_code if status_code is not None else "unknown",
                type(first_exc).__name__,
                provider_message,
            )
            message = provider_message.lower()
            if "api key" in message or "unauthorized" in message or "permission" in message or "403" in message:
                raise RuntimeError("Gemini rejected the API key or its image-generation permission. Check GEMINI_API_KEY and Gemini API access in Google AI Studio.") from first_exc
            if "quota" in message or "429" in message or "rate" in message:
                raise RuntimeError("Gemini image-generation quota or rate limit was reached. Wait and try again, or check the project's Gemini usage limits.") from first_exc
            status_label = f", HTTP {status_code}" if status_code is not None else ""
            raise RuntimeError(f"Gemini image generation failed ({type(first_exc).__name__}{status_label}). Check the Render logs for the provider error.") from first_exc

    raw, _mime = _image_bytes_from_interaction(response)
    try:
        with Image.open(io.BytesIO(raw)) as source:
            source.load()
            image = source.convert("RGBA")
        image.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        image.save(output, format="PNG", optimize=True)
        png_bytes = output.getvalue()
    except Exception as exc:
        raise RuntimeError("Gemini's response was not a valid PNG-compatible image.") from exc
    if len(png_bytes) > 8 * 1024 * 1024:
        raise RuntimeError("The generated logo is too large to attach. Generate a simpler logo concept.")
    encoded = base64.b64encode(png_bytes).decode("ascii")
    favicon = image.copy()
    favicon.thumbnail((128, 128), Image.Resampling.LANCZOS)
    favicon_output = io.BytesIO()
    favicon.save(favicon_output, format="PNG", optimize=True)
    favicon_encoded = base64.b64encode(favicon_output.getvalue()).decode("ascii")
    return {
        "data_uri": "data:image/png;base64," + encoded,
        "favicon_data_uri": "data:image/png;base64," + favicon_encoded,
        "png_bytes": png_bytes,
        "interaction_id": str(getattr(response, "id", "") or ""),
        "has_transparency": "A" in image.getbands() and image.getchannel("A").getextrema()[0] < 255,
    }


def generate_logo_data_uri(title: str, description: str, site_type: str, design_style: str) -> str | None:
    """Backward-compatible optional logo helper used by legacy build paths."""
    try:
        return generate_logo_asset(
            brand_name=title,
            industry=site_type,
            description=description,
            style=design_style,
        )["data_uri"]
    except Exception as exc:
        print(f"[!] Optional AI logo generation failed: {type(exc).__name__}: {str(exc)[:240]}")
        return None


def generate_hero_image_data_uri(title: str, description: str, site_type: str, design_style: str, design_direction: str = "", image_brief: str = "") -> str:
    """Generate a real, compressed hero photograph; failures are explicit and must block publishing."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "Hero image generation is not configured. Add GEMINI_API_KEY to the Render environment and redeploy."
        )
    from google import genai
    from google.genai import types
    from PIL import Image

    prompt = (
        "Create a polished, premium-quality commercial website photograph, not a graphic placeholder. "
        "Use a distinct, industry-specific editorial art direction grounded in the business and audience. "
        "Do not create a website screenshot, dashboard, generic UI, collage, text, letters, logo or watermark. "
        f"Business: {str(title)[:100]}. "
        f"Business description: {str(description)[:900]}. "
        f"Business category: {str(site_type)[:60]}. "
        f"Design style: {str(design_style)[:50]}. "
        f"Art direction: {str(design_direction)[:900]}. "
        f"Specific image brief: {str(image_brief)[:500]}. "
        "Show a believable subject, setting and visual atmosphere that directly communicate this business. "
        "Avoid unrelated props, generic office-team stock clichés and default technology dashboards. "
        "Use considered lighting, a clear focal point and intentional negative space for responsive cropping."
    )
    model = os.getenv("GEMINI_IMAGE_MODEL", "gemini-3.1-flash-image").strip() or "gemini-3.1-flash-image"
    try:
        client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=90_000,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
        response = client.interactions.create(
            model=model,
            input=prompt,
            response_format={
                "type": "image",
                "mime_type": "image/jpeg",
                "aspect_ratio": "16:9",
                "image_size": "1K",
            },
        )
        raw, _mime = _image_bytes_from_interaction(response)
        with Image.open(io.BytesIO(raw)) as source:
            source.load()
            image = source.convert("RGB")
        image.thumbnail((1600, 900), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        image.save(output, format="JPEG", quality=84, optimize=True)
        image_bytes = output.getvalue()
        if not image_bytes:
            raise RuntimeError("Gemini returned an empty hero image.")
        if len(image_bytes) > 3_500_000:
            raise RuntimeError("The generated hero image exceeds the 3.5 MB publishing limit.")
        encoded = base64.b64encode(image_bytes).decode("ascii")
        return "data:image/jpeg;base64," + encoded
    except Exception as exc:
        provider_message = str(exc).strip() or repr(exc)
        if api_key:
            provider_message = provider_message.replace(api_key, "[REDACTED]")
        provider_message = provider_message[:1200]
        logger.error(
            "[Gemini hero image generation] failed: model=%s exception=%s detail=%s",
            model,
            type(exc).__name__,
            provider_message,
        )
        if isinstance(exc, RuntimeError):
            raise
        lowered = provider_message.lower()
        if "429" in lowered or "quota" in lowered or "rate" in lowered:
            raise RuntimeError("Gemini hero image quota/rate limit reached. Check Google AI Studio usage or billing.") from exc
        if "403" in lowered or "401" in lowered or "api key" in lowered or "permission" in lowered:
            raise RuntimeError("Gemini rejected the API key or image-generation permission. Check GEMINI_API_KEY and model access.") from exc
        raise RuntimeError(
            f"Gemini hero image generation failed ({type(exc).__name__}). Check Render logs for the provider detail."
        ) from exc
