from __future__ import annotations

import logging
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)


@dataclass
class ImageAnalysisResult:
    """Results from analyzing a thumbnail image."""
    has_text: bool = False
    extracted_text: str = ""
    text_confidence: float = 0.0
    dominant_colors: List[Tuple[int, int, int]] = None  # RGB tuples
    is_portrait: bool = True
    brightness: float = 0.0
    contrast: float = 0.0
    error: Optional[str] = None

    def __post_init__(self):
        if self.dominant_colors is None:
            self.dominant_colors = []


def analyze_thumbnail_simple(
    image_url: str,
    download_dir: Path,
    timeout_seconds: int = 30,
) -> ImageAnalysisResult:
    """
    Simple thumbnail analysis that tries multiple approaches.
    Returns best-effort results even if some analyses fail.
    """
    result = ImageAnalysisResult()

    if not image_url:
        result.error = "No thumbnail URL provided"
        return result

    # Try to download the image
    image_path = _download_image(image_url, download_dir, timeout_seconds)
    if not image_path:
        result.error = f"Failed to download thumbnail from {image_url}"
        return result

    # Try OCR analysis
    ocr_result = _try_ocr_analysis(image_path)
    if ocr_result:
        result.has_text = True
        result.extracted_text = ocr_result.get("text", "")
        result.text_confidence = ocr_result.get("confidence", 0.0)

    # Try basic image analysis
    img_analysis = _try_basic_image_analysis(image_path)
    if img_analysis:
        result.dominant_colors = img_analysis.get("dominant_colors", [])
        result.is_portrait = img_analysis.get("is_portrait", True)
        result.brightness = img_analysis.get("brightness", 0.0)
        result.contrast = img_analysis.get("contrast", 0.0)

    # Clean up downloaded file
    try:
        image_path.unlink(missing_ok=True)
    except Exception:
        pass

    return result


def _download_image(
    url: str,
    download_dir: Path,
    timeout_seconds: int,
) -> Optional[Path]:
    """Download image from URL to temporary file."""
    import httpx

    try:
        download_dir.mkdir(parents=True, exist_ok=True)
        temp_file = tempfile.NamedTemporaryFile(
            suffix=".jpg",
            dir=download_dir,
            delete=False,
        )
        temp_path = Path(temp_file.name)
        temp_file.close()

        with httpx.Client(timeout=timeout_seconds) as client:
            response = client.get(url)
            response.raise_for_status()
            temp_path.write_bytes(response.content)

        if temp_path.stat().st_size == 0:
            temp_path.unlink(missing_ok=True)
            return None

        return temp_path
    except Exception as e:
        logger.debug("Failed to download image %s: %s", url, e)
        return None


def _try_ocr_analysis(image_path: Path) -> Optional[dict]:
    """Try OCR analysis using available libraries."""
    # Try pytesseract first
    try:
        import pytesseract
        from PIL import Image

        img = Image.open(image_path)
        text = pytesseract.image_to_string(img)
        # Simple confidence estimation based on text length and character diversity
        confidence = min(len(text) / 100, 1.0) if text else 0.0

        if text and len(text.strip()) > 3:  # More than just a few characters
            return {"text": text.strip(), "confidence": confidence}
    except ImportError:
        logger.debug("pytesseract not available for OCR")
    except Exception as e:
        logger.debug("OCR failed: %s", e)

    # Try easyocr as fallback
    try:
        import easyocr

        reader = easyocr.Reader(['en'])
        results = reader.readtext(str(image_path))
        if results:
            text = " ".join([result[1] for result in results])
            # Average confidence across detections
            confidence = sum(result[2] for result in results) / len(results)
            return {"text": text, "confidence": confidence}
    except ImportError:
        logger.debug("easyocr not available for OCR")
    except Exception as e:
        logger.debug("easyocr failed: %s", e)

    return None


def _try_basic_image_analysis(image_path: Path) -> Optional[dict]:
    """Basic image analysis without heavy dependencies."""
    try:
        from PIL import Image, ImageStat
        import colorsys

        img = Image.open(image_path)

        # Basic dimensions
        width, height = img.size
        is_portrait = height > width

        # Convert to RGB if needed
        if img.mode != "RGB":
            img = img.convert("RGB")

        # Calculate brightness and contrast
        stat = ImageStat.Stat(img)
        brightness = sum(stat.mean) / 3 / 255  # Normalize to 0-1

        # Simple contrast estimation
        r_range = stat.extrema[0][1] - stat.extrema[0][0]
        g_range = stat.extrema[1][1] - stat.extrema[1][0]
        b_range = stat.extrema[2][1] - stat.extrema[2][0]
        contrast = (r_range + g_range + b_range) / 3 / 255

        # Simple dominant color extraction (k-means would be better but heavier)
        # For now, just sample some pixels
        pixels = list(img.getdata())
        sample_size = min(1000, len(pixels))
        step = len(pixels) // sample_size if len(pixels) > sample_size else 1
        sampled_pixels = pixels[::step][:sample_size]

        # Group similar colors
        dominant_colors = []
        for r, g, b in sampled_pixels[:5]:  # Just take first few as samples
            dominant_colors.append((r, g, b))

        return {
            "is_portrait": is_portrait,
            "brightness": brightness,
            "contrast": contrast,
            "dominant_colors": dominant_colors,
        }
    except ImportError:
        logger.debug("PIL not available for image analysis")
    except Exception as e:
        logger.debug("Basic image analysis failed: %s", e)

    return None


def extract_book_covers_from_text(text: str) -> List[str]:
    """
    Heuristic extraction of potential book titles from OCR text.
    Looks for patterns that might indicate book covers.
    """
    if not text:
        return []

    import re

    # Common patterns in book covers
    patterns = [
        r'"([^"]+)"',  # Text in quotes
        r'by\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2})',  # "by Author Name"
        r'([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,4})',  # Title-case phrases
        r'ISBN[:\s]*([\d\-X]+)',  # ISBN numbers
    ]

    candidates = []
    for pattern in patterns:
        matches = re.findall(pattern, text)
        for match in matches:
            if isinstance(match, str) and len(match) > 3:
                candidates.append(match.strip())

    # Deduplicate while preserving order
    seen = set()
    unique_candidates = []
    for cand in candidates:
        if cand not in seen:
            seen.add(cand)
            unique_candidates.append(cand)

    return unique_candidates[:10]  # Limit results