"""Stage 2: blind per-image VLM inspection with payload normalization."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import uuid
from io import BytesIO
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from schemas import ImageObservation
from client import call_with_tool

PROMPT = (Path(__file__).parent / "prompts" / "inspect.md").read_text()
PROMPT_VERSION = "v2"
CACHE_DIR = Path(__file__).parent / "cache"
CACHE_DIR.mkdir(exist_ok=True)
IMAGE_CACHE_DIR = CACHE_DIR / "stage2_inspect"
IMAGE_CACHE_DIR.mkdir(exist_ok=True)
MAX_VLM_IMAGE_BYTES = 9 * 1024 * 1024
SIZE_POLICY_VERSION = "max9mb_resize_v1"

MODEL = "claude-sonnet-4-6"

TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "image_id": {"type": "string"},
        "decodable": {"type": "boolean"},
        "detected_object": {
            "type": "string",
            "enum": ["car", "laptop", "package", "person", "scene", "other", "unclear"],
        },
        "overall_condition": {
            "type": "string",
            "enum": ["pristine", "minor_wear", "visible_damage", "severe_damage", "unclear"],
        },
        "damages": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "damage_type": {"type": "string"},
                    "location": {"type": "string"},
                    "extent": {"type": "string", "enum": ["minor", "moderate", "severe"]},
                    "confidence": {"type": "number"},
                },
                "required": ["damage_type", "location", "extent", "confidence"],
            },
        },
        "quality": {
            "type": "object",
            "properties": {
                "blur": {"type": "string", "enum": ["sharp", "mild", "heavy"]},
                "lighting": {"type": "string", "enum": ["good", "poor", "extreme"]},
                "resolution_ok": {"type": "boolean"},
                "shows_relevant_area": {"type": "string", "enum": ["yes", "no", "unclear"]},
                "heavily_cropped_or_obstructed": {"type": "boolean"},
            },
            "required": [
                "blur",
                "lighting",
                "resolution_ok",
                "shows_relevant_area",
                "heavily_cropped_or_obstructed",
            ],
        },
        "auth_flags": {"type": "array", "items": {"type": "string"}},
        "ocr_text": {"type": ["string", "null"]},
        "ocr_injection_detected": {"type": "boolean"},
        "description": {"type": "string"},
    },
    "required": [
        "image_id",
        "decodable",
        "detected_object",
        "overall_condition",
        "damages",
        "quality",
        "auth_flags",
        "ocr_injection_detected",
        "description",
    ],
}


def _sniff_media_type(image_bytes: bytes) -> str | None:
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if image_bytes.startswith(b"GIF87a") or image_bytes.startswith(b"GIF89a"):
        return "image/gif"
    if image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    if b"ftyp" in image_bytes[4:12] and b"avif" in image_bytes[:32]:
        return "image/avif"
    return None


def _undecodable_observation(image_id: str, reason: str) -> ImageObservation:
    return ImageObservation(
        image_id=image_id,
        decodable=False,
        detected_object="unclear",
        overall_condition="unclear",
        damages=[],
        quality={
            "blur": "heavy",
            "lighting": "poor",
            "resolution_ok": False,
            "shows_relevant_area": "unclear",
            "heavily_cropped_or_obstructed": True,
        },
        auth_flags=["none"],
        ocr_text=None,
        ocr_injection_detected=False,
        description=reason,
    )


def _load_pillow():
    try:
        from PIL import Image, ImageOps
    except ImportError as e:
        raise RuntimeError("Pillow is required to resize or convert oversized/AVIF images.") from e
    return Image, ImageOps


def _pillow_to_jpeg(image_bytes: bytes, *, max_side: int | None, quality: int) -> bytes:
    Image, ImageOps = _load_pillow()
    with Image.open(BytesIO(image_bytes)) as image:
        image = ImageOps.exif_transpose(image)
        if max_side is not None:
            image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        if image.mode in {"RGBA", "LA", "P"}:
            background = Image.new("RGB", image.size, (255, 255, 255))
            if image.mode == "P":
                image = image.convert("RGBA")
            background.paste(image, mask=image.getchannel("A") if "A" in image.getbands() else None)
            image = background
        elif image.mode != "RGB":
            image = image.convert("RGB")

        out = BytesIO()
        image.save(out, format="JPEG", quality=quality, optimize=True)
        return out.getvalue()


def _apply_oversize_policy(payload_bytes: bytes, media_type: str, image_hash: str) -> tuple[bytes, str]:
    """
    Pseudo-policy for large uploads before sending to the VLM:
      - accept images below 9 MB as-is
      - if over 9 MB, resize longest side <= 2048 and JPEG quality ~85
      - if still over 9 MB, retry quality ~75
      - if still over 9 MB, resize longest side <= 1600

    Uses Pillow for resize/compression; no ffmpeg is used for this policy.
    """
    if len(payload_bytes) <= MAX_VLM_IMAGE_BYTES:
        return payload_bytes, media_type

    attempts = [
        ("2048_q85", 2048, 85),
        ("2048_q75", 2048, 75),
        ("1600_q75", 1600, 75),
    ]
    last = payload_bytes
    for label, max_side, quality in attempts:
        output_path = IMAGE_CACHE_DIR / f"{image_hash}_{label}.jpg"
        if output_path.exists():
            candidate = output_path.read_bytes()
        else:
            candidate = _pillow_to_jpeg(payload_bytes, max_side=max_side, quality=quality)
            output_path.write_bytes(candidate)
        last = candidate
        if len(candidate) <= MAX_VLM_IMAGE_BYTES:
            return candidate, "image/jpeg"

    return last, "image/jpeg"


def _convert_avif_with_pillow(image_bytes: bytes, image_hash: str) -> bytes:
    converted_path = IMAGE_CACHE_DIR / f"{image_hash}_avif_q85.jpg"
    if converted_path.exists():
        return converted_path.read_bytes()
    converted = _pillow_to_jpeg(image_bytes, max_side=None, quality=85)
    converted_path.write_bytes(converted)
    return converted


def _image_payload(image_bytes: bytes) -> tuple[bytes, str]:
    media_type = _sniff_media_type(image_bytes)
    image_hash = hashlib.sha256(image_bytes).hexdigest()[:24]
    if media_type == "image/avif":
        payload_bytes, payload_media_type = _convert_avif_with_pillow(image_bytes, image_hash), "image/jpeg"
    elif media_type in {"image/jpeg", "image/png", "image/gif", "image/webp"}:
        payload_bytes, payload_media_type = image_bytes, media_type
    else:
        raise RuntimeError("Unsupported or unrecognized image format.")

    if len(image_bytes) > MAX_VLM_IMAGE_BYTES or len(payload_bytes) > MAX_VLM_IMAGE_BYTES:
        return _apply_oversize_policy(payload_bytes, payload_media_type, image_hash)
    return payload_bytes, payload_media_type


def _cache_key(image_bytes: bytes) -> str:
    h = hashlib.sha256(image_bytes).hexdigest()[:24]
    if len(image_bytes) > MAX_VLM_IMAGE_BYTES:
        return f"{h}_{PROMPT_VERSION}_{SIZE_POLICY_VERSION}"
    return f"{h}_{PROMPT_VERSION}"


def inspect_image(image_path: Path, image_id: str) -> ImageObservation:
    image_bytes = image_path.read_bytes()
    key = _cache_key(image_bytes)
    cache_file = IMAGE_CACHE_DIR / f"{key}.json"
    legacy_cache_file = CACHE_DIR / f"{key}.json"

    if cache_file.exists():
        return ImageObservation(**json.loads(cache_file.read_text(encoding="utf-8")))
    if legacy_cache_file.exists():
        obs = ImageObservation(**json.loads(legacy_cache_file.read_text(encoding="utf-8")))
        _write_observation_cache(cache_file, obs)
        return obs

    try:
        payload_bytes, media_type = _image_payload(image_bytes)
    except (OSError, RuntimeError) as e:
        obs = _undecodable_observation(image_id, f"Image could not be decoded or converted: {e}")
        _write_observation_cache(cache_file, obs)
        return obs

    b64 = base64.standard_b64encode(payload_bytes).decode("utf-8")
    result = call_with_tool(
        stage="stage2_inspect",
        model=MODEL,
        system="You inspect a single image for an automated damage-review pipeline.",
        messages=[{
            "role": "user",
            "content": [
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": media_type, "data": b64},
                },
                {"type": "text", "text": PROMPT},
            ],
        }],
        tool_name="image_observation",
        tool_schema=TOOL_SCHEMA,
        max_tokens=1000,
        temperature=0.0,
    )
    result["image_id"] = image_id
    obs = ImageObservation(**result)
    _write_observation_cache(cache_file, obs)
    return obs


def _write_observation_cache(cache_file: Path, obs: ImageObservation) -> None:
    tmp = cache_file.with_name(f".{cache_file.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(obs.model_dump_json(), encoding="utf-8")
    os.replace(tmp, cache_file)


def _inspect_one(path_str: str, image_id: str, dataset_root: Path) -> ImageObservation:
    full_path = dataset_root / path_str
    if not full_path.exists():
        return _undecodable_observation(image_id, "Image file not found on disk.")
    return inspect_image(full_path, image_id)


def inspect_images(
    image_paths: list[str],
    image_ids: list[str],
    dataset_root: Path,
    max_workers: int = 1,
) -> list[ImageObservation]:
    pairs = list(zip(image_paths, image_ids))
    if max_workers <= 1 or len(pairs) <= 1:
        return [_inspect_one(path_str, image_id, dataset_root) for path_str, image_id in pairs]

    workers = min(max_workers, len(pairs))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        return list(executor.map(lambda pair: _inspect_one(pair[0], pair[1], dataset_root), pairs))
