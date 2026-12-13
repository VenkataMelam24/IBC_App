"""Google Cloud Vision OCR for scanned invoices and photos.

Vision returns text in reading blocks, which on a table often puts a column's cells (or a
label and its value) on separate lines. The invoice parser expects one table row per line
("name qty unit-price total"), so the text is rebuilt from word positions: words whose
vertical centres line up form one row, read left to right.
"""

import base64
import logging
from statistics import median

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

VISION_URL = "https://vision.googleapis.com/v1/{method}?key={key}"
MAX_PDF_PAGES = 5  # files:annotate reads at most 5 pages synchronously
TIMEOUT_SECONDS = 60


class GoogleVisionError(Exception):
    pass


def _word_points(word):
    box = word.get("boundingBox") or {}
    points = box.get("vertices") or box.get("normalizedVertices") or []
    if len(points) != 4:
        return None
    return [(p.get("x", 0), p.get("y", 0)) for p in points]


def _words_from_page(page):
    words = []
    for block in page.get("blocks", []):
        for paragraph in block.get("paragraphs", []):
            for word in paragraph.get("words", []):
                symbols = word.get("symbols", [])
                text = "".join(symbol.get("text", "") for symbol in symbols)
                points = _word_points(word)
                if not text or points is None:
                    continue
                last_break = ((symbols[-1].get("property") or {}).get("detectedBreak") or {}).get("type") if symbols else None
                # Vision lists corners clockwise from the text's own top-left, so the
                # top edge (corner 0 -> 1) follows the text line even on a tilted photo.
                (x0, y0), (x1, y1), (x2, y2), (x3, y3) = points
                xs = [x0, x1, x2, x3]
                words.append(
                    {
                        "text": text,
                        "left": min(xs),
                        "right": max(xs),
                        "cx": sum(xs) / 4,
                        "cy": (y0 + y1 + y2 + y3) / 4,
                        "height": max(((x3 - x0) ** 2 + (y3 - y0) ** 2) ** 0.5, 1e-6),
                        "slope": (y1 - y0) / (x1 - x0) if abs(x1 - x0) > 1e-9 else None,
                        "space_after": last_break in {"SPACE", "SURE_SPACE", "EOL_SURE_SPACE", "LINE_BREAK"},
                    }
                )
    return words


def _page_slope(words):
    """Median tilt of the text lines (dy per dx); 0 for a straight scan."""
    slopes = [w["slope"] for w in words if w["slope"] is not None and (w["right"] - w["left"]) > w["height"]]
    return median(slopes) if slopes else 0.0


def _rows_from_words(words):
    if not words:
        return []
    typical_height = median(word["height"] for word in words)
    # Straighten a tilted photo: measure each word's height on the page as if the lines were level.
    slope = _page_slope(words)
    for word in words:
        word["center"] = word["cy"] - slope * word["cx"]
    rows = []
    for word in sorted(words, key=lambda w: w["center"]):
        row = rows[-1] if rows else None
        if row is not None and abs(word["center"] - row["center"]) <= typical_height * 0.5:
            row["words"].append(word)
            row["center"] = sum(w["center"] for w in row["words"]) / len(row["words"])
        else:
            rows.append({"center": word["center"], "words": [word]})

    lines = []
    for row in rows:
        parts = []
        previous = None
        for word in sorted(row["words"], key=lambda w: w["left"]):
            if previous is not None:
                gap = word["left"] - previous["right"]
                # Keep "27" "," "50" together as "27,50"; real word gaps get a space.
                tight = gap < typical_height * 0.25 and not previous["space_after"]
                parts.append("" if tight else " ")
            parts.append(word["text"])
            previous = word
        lines.append("".join(parts).strip())
    return [line for line in lines if line]


def text_from_annotation(annotation):
    """Rebuild row-per-line text from one fullTextAnnotation."""
    lines = []
    for page in (annotation or {}).get("pages", []):
        lines.extend(_rows_from_words(_words_from_page(page)))
    if not lines:
        return ((annotation or {}).get("text") or "").strip()
    return "\n".join(lines).strip()


def _post(method, payload):
    api_key = (getattr(settings, "GOOGLE_VISION_API_KEY", "") or "").strip()
    if not api_key:
        raise GoogleVisionError("GOOGLE_VISION_API_KEY is not set.")
    try:
        response = requests.post(VISION_URL.format(method=method, key=api_key), json=payload, timeout=TIMEOUT_SECONDS)
    except requests.RequestException as exc:
        raise GoogleVisionError(f"Google Vision request failed: {exc.__class__.__name__}") from exc
    if not response.ok:
        try:
            message = response.json().get("error", {}).get("message", "")
        except ValueError:
            message = ""
        raise GoogleVisionError(f"Google Vision returned HTTP {response.status_code}. {message}".strip())
    return response.json()


def extract_text_with_google_vision(file_name, content, content_type):
    """Return the invoice text, one table row per line. Raises GoogleVisionError."""
    encoded = base64.b64encode(content).decode("ascii")
    feature = [{"type": "DOCUMENT_TEXT_DETECTION"}]
    context = {"languageHints": ["de", "en"]}

    if content_type in {"application/pdf", "image/tiff"}:
        result = _post(
            "files:annotate",
            {
                "requests": [
                    {
                        "inputConfig": {"content": encoded, "mimeType": content_type},
                        "features": feature,
                        "imageContext": context,
                        "pages": list(range(1, MAX_PDF_PAGES + 1)),
                    }
                ]
            },
        )
        file_responses = (result.get("responses") or [{}])[0]
        if file_responses.get("error"):
            raise GoogleVisionError(file_responses["error"].get("message", "Google Vision error"))
        page_responses = file_responses.get("responses") or []
    else:
        result = _post(
            "images:annotate",
            {"requests": [{"image": {"content": encoded}, "features": feature, "imageContext": context}]},
        )
        page_responses = result.get("responses") or []

    texts = []
    for page_response in page_responses:
        if page_response.get("error"):
            raise GoogleVisionError(page_response["error"].get("message", "Google Vision error"))
        text = text_from_annotation(page_response.get("fullTextAnnotation"))
        if text:
            texts.append(text)
    raw_text = "\n".join(texts).strip()
    if not raw_text:
        raise GoogleVisionError("Google Vision found no text in the invoice.")
    logger.info("Google Vision read %s: %s lines", file_name, raw_text.count("\n") + 1)
    return raw_text
