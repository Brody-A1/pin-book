"""Google Lens photo search for Pin Book, via SerpAPI.

Ported from the Pro Flipper IQ analyzer's lens.py (same upload + search
flow, same 500 KB image rule). The key comes from the SERPAPI_API_KEY
environment variable only — never from a file, never logged.

SerpAPI free tier: 250 searches/month; only successful searches count.
Upload: POST https://serpapi.com/image, multipart field "image".
Search: GET https://serpapi.com/search.json, engine=google_lens.
The image_id from an upload expires after 10 minutes.

search_pinpics is the same SerpAPI account doing a plain Google search
restricted to pinpics.com: PinPics pages 403 to automated fetches, so
an unknown pin's set is read off the search response, never by
fetching pinpics.com.
"""
import io
import os

import requests

SERPAPI_IMAGE_URL = "https://serpapi.com/image"
SERPAPI_SEARCH_URL = "https://serpapi.com/search.json"
UPLOAD_MAX_BYTES = 500 * 1024
UPLOAD_TARGET_BYTES = 480 * 1024  # safety margin under SerpAPI's 500 KB cap


def lens_configured():
    """True only when a SerpAPI key is present in the environment."""
    return bool(os.environ.get("SERPAPI_API_KEY", "").strip())


def _sniff_upload_mime(image_bytes):
    if image_bytes.startswith(b"\x89PNG"):
        return "image/png"
    if image_bytes.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if image_bytes.startswith(b"RIFF") and b"WEBP" in image_bytes[:12]:
        return "image/webp"
    return None


def _prepare_upload_bytes(image_bytes):
    """Return upload-ready bytes (JPEG/PNG/WebP, under the 500 KB cap), or
    None when the image cannot be made uploadable.

    Photos already under the cap in a supported format pass through
    untouched. Anything bigger (or in another format) is re-encoded as
    JPEG, stepping down quality and dimensions until it fits — phone
    photos routinely exceed 500 KB, so without this the Lens step would
    fail on exactly the photos users actually upload.
    """
    if not image_bytes:
        return None
    mime = _sniff_upload_mime(image_bytes)
    if mime is not None and len(image_bytes) <= UPLOAD_TARGET_BYTES:
        return image_bytes
    try:
        from PIL import Image

        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    except Exception:
        return None
    for max_side, quality in ((1600, 85), (1200, 80), (800, 70), (600, 60)):
        frame = img.copy()
        frame.thumbnail((max_side, max_side))
        out = io.BytesIO()
        frame.save(out, format="JPEG", quality=quality)
        data = out.getvalue()
        if len(data) <= UPLOAD_TARGET_BYTES:
            return data
    return None


def upload_image(image_bytes, api_key):
    """Upload bytes to SerpAPI's Image API; return the image_id.

    Raises ValueError with a short message on any failure — never a raw
    dump, never the key.
    """
    data = _prepare_upload_bytes(image_bytes)
    if data is None:
        raise ValueError("That photo could not be read. Try a fresh photo.")
    try:
        resp = requests.post(
            SERPAPI_IMAGE_URL,
            params={"api_key": api_key},
            files={"image": ("photo.jpg", data, "image/jpeg")},
            timeout=60,
        )
    except Exception as exc:  # noqa: BLE001 - surfaced as a short note
        raise ValueError(f"Photo upload failed: {exc}") from exc
    if resp.status_code != 200:
        raise ValueError(f"Photo upload returned HTTP {resp.status_code}.")
    try:
        payload = resp.json()
    except Exception:
        raise ValueError("Photo upload returned invalid JSON.") from None
    if not isinstance(payload, dict) or payload.get("error"):
        raise ValueError(
            f"Photo upload failed: {payload.get('error', 'unknown error')}"
            if isinstance(payload, dict)
            else "Photo upload failed."
        )
    image_id = payload.get("image_id")
    if not isinstance(image_id, str) or not image_id:
        raise ValueError("Photo upload returned no image_id.")
    return image_id


def _str_or_none(value):
    return value if isinstance(value, str) and value.strip() else None


def search_lens(api_key, image_id):
    """One Google Lens search (type=all); return candidate dicts.

    Each candidate: {title, link, source, thumbnail, match_kind
    ("visual" | "organic"), exact_match (bool), price_text (str | None),
    snippet (str | None)}. Visual matches first (top 25), then organic
    results (up to 10 more), deduplicated by link. Raises ValueError on
    HTTP/contract failure; an empty list is a successful search with no
    matches, not an error.
    """
    params = {
        "engine": "google_lens",
        "api_key": api_key,
        "type": "all",
        "hl": "en",
        "gl": "us",
        "image_id": image_id,
    }
    try:
        resp = requests.get(SERPAPI_SEARCH_URL, params=params, timeout=60)
    except Exception as exc:  # noqa: BLE001 - surfaced as a short note
        raise ValueError(f"Photo search failed: {exc}") from exc
    if resp.status_code != 200:
        raise ValueError(f"Photo search returned HTTP {resp.status_code}.")
    try:
        payload = resp.json()
    except Exception:
        raise ValueError("Photo search returned invalid JSON.") from None
    if not isinstance(payload, dict) or payload.get("error"):
        raise ValueError(
            f"Photo search failed: {payload.get('error', 'unknown error')}"
            if isinstance(payload, dict)
            else "Photo search failed."
        )
    candidates = []
    seen_links = set()
    matches = payload.get("visual_matches")
    if isinstance(matches, list):
        for m in matches[:25]:
            if not isinstance(m, dict):
                continue
            title = m.get("title")
            if not isinstance(title, str) or not title.strip():
                continue
            link = _str_or_none(m.get("link"))
            if link and link in seen_links:
                continue
            if link:
                seen_links.add(link)
            candidates.append(
                {
                    "title": title.strip(),
                    "link": link,
                    "source": _str_or_none(m.get("source")),
                    "thumbnail": _str_or_none(m.get("thumbnail")),
                    "match_kind": "visual",
                    "exact_match": bool(m.get("exact_matches")),
                    "price_text": None,
                    "snippet": None,
                }
            )
    organic = payload.get("organic_results")
    if isinstance(organic, list):
        for o in organic:
            if len(candidates) >= 35:
                break
            if not isinstance(o, dict):
                continue
            title = o.get("title")
            if not isinstance(title, str) or not title.strip():
                continue
            link = _str_or_none(o.get("link"))
            if link and link in seen_links:
                continue
            if link:
                seen_links.add(link)
            candidates.append(
                {
                    "title": title.strip(),
                    "link": link,
                    "source": _str_or_none(o.get("source")),
                    "thumbnail": _str_or_none(o.get("thumbnail")),
                    "match_kind": "organic",
                    "exact_match": False,
                    "price_text": None,
                    "snippet": _str_or_none(o.get("snippet")),
                }
            )
    return candidates


def search_pinpics(api_key, query):
    """One Google search (engine=google). The query is passed through
    as-is — the caller restricts it to pinpics.com with
    site:pinpics.com, since PinPics pages 403 to automated fetches
    and the set name, PP number and year are read off the search
    response only, never by fetching pinpics.com. Returns organic
    results [{title, link, snippet}]. Raises ValueError on
    HTTP/contract failure; an empty list is a successful search with
    no matches, not an error.
    """
    params = {
        "engine": "google",
        "api_key": api_key,
        "q": query,
        "hl": "en",
        "gl": "us",
        "num": 10,
    }
    try:
        resp = requests.get(SERPAPI_SEARCH_URL, params=params, timeout=60)
    except Exception as exc:  # noqa: BLE001 - surfaced as a short note
        raise ValueError(f"PinPics search failed: {exc}") from exc
    if resp.status_code != 200:
        raise ValueError(f"PinPics search returned HTTP {resp.status_code}.")
    try:
        payload = resp.json()
    except Exception:
        raise ValueError("PinPics search returned invalid JSON.") from None
    if not isinstance(payload, dict) or payload.get("error"):
        raise ValueError(
            f"PinPics search failed: {payload.get('error', 'unknown error')}"
            if isinstance(payload, dict)
            else "PinPics search failed."
        )
    results = []
    organic = payload.get("organic_results")
    if isinstance(organic, list):
        for o in organic:
            if not isinstance(o, dict):
                continue
            title = o.get("title")
            if not isinstance(title, str) or not title.strip():
                continue
            results.append(
                {
                    "title": title.strip(),
                    "link": _str_or_none(o.get("link")),
                    "snippet": _str_or_none(o.get("snippet")),
                }
            )
    return results
