"""
Local CPU Full-Page OCR utilities using pypdfium2 + RapidOCR (ONNX Runtime),
with automatic Hybrid Khmer Rescue via Tesseract (-l khm / khm+eng).

Returns word bounding boxes in the exact same coordinate format as
pdfplumber's page.extract_words() (in PDF points), so existing bank
parsers work seamlessly on scanned/image-only PDFs without a GPU.
"""

import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import numpy as np
from banks.khmer_utils import clean_khmer_text
from banks.ocr_utils import is_ocr_available as is_tesseract_available, ocr_crop

_ocr_engine = None
_ocr_lock = threading.Lock()
_pdfium_lock = threading.Lock()
_cache_lock = threading.Lock()
_page_ocr_cache = {}
_MAX_CACHE_ENTRIES = 8
_ocr_import_error = None
_AMOUNT_LIKE_RE = re.compile(r'^-?[\d,]+(?:\.\d{1,2})?$')
_CLEAN_ASCII_TOKEN_RE = re.compile(r'^[A-Za-z0-9\s#./:@(),^%+\-_|*&\'"]+$')


def is_full_ocr_available():
    """Return True if rapidocr-onnxruntime and pypdfium2 are importable."""
    global _ocr_import_error
    try:
        import pypdfium2  # noqa: F401
        from rapidocr_onnxruntime import RapidOCR  # noqa: F401
        return True
    except Exception as exc:
        _ocr_import_error = exc
        return False


def _get_ocr_engine():
    """Lazy-load a singleton RapidOCR instance (CPU ONNX), thread-safe."""
    global _ocr_engine
    if _ocr_engine is None:
        with _ocr_lock:
            if _ocr_engine is None:
                from rapidocr_onnxruntime import RapidOCR
                _ocr_engine = RapidOCR()
    return _ocr_engine


def _has_khmer(text):
    return any(0x1780 <= ord(c) <= 0x17FF for c in text)


def _needs_khmer_rescue(text, score, x0_pt, x1_pt, page_width):
    """
    Detect whether a RapidOCR bounding box likely contains Khmer script.
    RapidOCR's default model (English/Chinese) reliably draws boxes around Khmer
    text, then outputs either CJK/non-ASCII characters or low-confidence text.
    """
    # Only check boxes inside the description/details zone (never dates or amounts)
    if x0_pt < page_width * 0.10 or x1_pt > page_width * 0.65:
        return False
    if _AMOUNT_LIKE_RE.match(text):
        return False

    has_non_ascii = any(ord(c) > 127 for c in text)
    if has_non_ascii:
        return True
    # Avoid spawning Khmer Tesseract on clean ASCII English/reference text
    if _CLEAN_ASCII_TOKEN_RE.match(text):
        return False
    if score is not None and float(score) < 0.55:
        return True
    return False


def _rescue_khmer_box(pil_img, box, text):
    """
    Crop the suspected Khmer bounding box from the rendered PIL image and run
    Tesseract (-l khm or khm+eng). Only returns the rescued text if real Khmer
    Unicode characters (U+1780..U+17FF) are detected.
    """
    xs = [pt[0] for pt in box]
    ys = [pt[1] for pt in box]
    pad_x = 6
    pad_y = 8  # Extra vertical padding so Khmer upper/subscript vowels aren't clipped
    crop_box = (
        max(0, int(min(xs)) - pad_x),
        max(0, int(min(ys)) - pad_y),
        min(pil_img.width, int(max(xs)) + pad_x),
        min(pil_img.height, int(max(ys)) + pad_y),
    )
    cropped = pil_img.crop(crop_box)

    # Use pure 'khm' when there are no clean ASCII words; 'khm+eng' for mixed lines like 'Remark: ...'
    has_ascii_word = bool(re.search(r'[A-Za-z]{3,}', text))
    lang = "khm+eng" if has_ascii_word else "khm"

    rescued = ocr_crop(cropped, lang=lang)
    if rescued and _has_khmer(rescued):
        return clean_khmer_text(rescued)
    return None


def _split_box_into_words(text, x0, x1, top, bottom):
    """
    Split a multi-word OCR bounding box into individual word dicts
    compatible with pdfplumber.extract_words(), distributing horizontal
    coordinates proportionally across character spans.
    """
    parts = text.split()
    if not parts:
        return []
    if len(parts) == 1:
        return [{
            'text': parts[0],
            'x0': x0,
            'x1': x1,
            'top': top,
            'bottom': bottom,
        }]

    total_len = len(text)
    box_width = max(x1 - x0, 1.0)
    words = []
    cursor = 0
    for part in parts:
        start_idx = text.find(part, cursor)
        if start_idx == -1:
            start_idx = cursor
        end_idx = start_idx + len(part)
        cursor = end_idx

        wx0 = x0 + (start_idx / total_len) * box_width
        wx1 = x0 + (end_idx / total_len) * box_width
        words.append({
            'text': part,
            'x0': wx0,
            'x1': wx1,
            'top': top,
            'bottom': bottom,
        })
    return words


def _make_cache_key(pdf_path, page_index, page_width, page_height, dpi, use_khmer_ocr):
    try:
        mtime = os.path.getmtime(pdf_path)
    except OSError:
        mtime = 0
    return (os.path.abspath(pdf_path), mtime, page_index, round(float(page_width), 1), round(float(page_height), 1), dpi, bool(use_khmer_ocr))


def extract_words_ocr(pdf_path, page_index, page_width, page_height, dpi=240, min_score=0.35, use_khmer_ocr=True):
    """
    Render a single PDF page to an image with pypdfium2, run local CPU RapidOCR,
    surgically rescue any Khmer description boxes with Tesseract (-l khm),
    and return pdfplumber-compatible word dicts scaled to PDF points.
    """
    if not is_full_ocr_available():
        print(f"Local full-page OCR not available: {_ocr_import_error}")
        return []

    cache_key = _make_cache_key(pdf_path, page_index, page_width, page_height, dpi, use_khmer_ocr)
    with _cache_lock:
        cached = _page_ocr_cache.get(cache_key)
        if cached is not None:
            return [dict(w) for w in cached]

    import pypdfium2 as pdfium

    # pypdfium2's C library is not thread-safe for concurrent renders; guard the fast render step
    with _pdfium_lock:
        pdf_doc = pdfium.PdfDocument(pdf_path)
        try:
            page = pdf_doc[page_index]
            scale = dpi / 72.0
            bitmap = page.render(scale=scale)
            pil_img = bitmap.to_pil()
            img_w, img_h = pil_img.size
            img_np = np.array(pil_img)
        finally:
            pdf_doc.close()

    engine = _get_ocr_engine()
    results, _ = engine(img_np)
    if not results:
        return []

    can_rescue_khmer = use_khmer_ocr and is_tesseract_available()
    x_scale = page_width / float(img_w)
    y_scale = page_height / float(img_h)

    words = []
    for box, text, score in results:
        if not text or not text.strip():
            continue

        clean_text = text.strip()
        xs = [pt[0] for pt in box]
        ys = [pt[1] for pt in box]
        x0 = min(xs) * x_scale
        x1 = max(xs) * x_scale
        top = min(ys) * y_scale
        bottom = max(ys) * y_scale

        # Hybrid Khmer rescue: hand suspected Khmer boxes to Tesseract (-l khm)
        if can_rescue_khmer and _needs_khmer_rescue(clean_text, score, x0, x1, page_width):
            rescued = _rescue_khmer_box(pil_img, box, clean_text)
            if rescued:
                words.extend(_split_box_into_words(rescued, x0, x1, top, bottom))
                continue

        if score is not None and float(score) < min_score:
            continue

        words.extend(_split_box_into_words(clean_text, x0, x1, top, bottom))

    with _cache_lock:
        if len(_page_ocr_cache) >= _MAX_CACHE_ENTRIES:
            _page_ocr_cache.pop(next(iter(_page_ocr_cache)))
        _page_ocr_cache[cache_key] = [dict(w) for w in words]

    return words


def extract_pages_words_ocr(pdf_path, page_specs, dpi=240, min_score=0.35, use_khmer_ocr=True, progress_callback=None, max_workers=None):
    """
    Run Local CPU OCR across multiple pages in parallel using ThreadPoolExecutor
    (ONNX Runtime and Tesseract subprocesses release Python's GIL).

    page_specs: list of (page_index, page_width, page_height)
    Returns dict mapping page_index -> list[word_dict].
    """
    if not page_specs or not is_full_ocr_available():
        return {}

    # Warm up the singleton ONNX engine once before spawning worker threads
    _get_ocr_engine()

    total = len(page_specs)
    workers = max_workers or min(4, max(1, (os.cpu_count() or 2)))
    workers = min(workers, total)

    results_by_page = {}
    completed = 0

    def _run_one(spec):
        idx, pw, ph = spec
        return idx, extract_words_ocr(
            pdf_path, idx, pw, ph,
            dpi=dpi,
            min_score=min_score,
            use_khmer_ocr=use_khmer_ocr,
        )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_run_one, spec) for spec in page_specs]
        try:
            for fut in as_completed(futures):
                idx, page_words = fut.result()
                results_by_page[idx] = page_words
                completed += 1
                if progress_callback:
                    try:
                        progress_callback(completed, total, "Smart OCR")
                    except TypeError:
                        progress_callback(completed, total)
        except BaseException:
            for fut in futures:
                fut.cancel()
            raise

    return results_by_page


def extract_page_text_ocr(pdf_path, page_index=0, page_width=None, page_height=None, dpi=240, use_khmer_ocr=True):
    """
    Extract plain text from a single PDF page via local CPU OCR at full 240 DPI.
    When page_width and page_height are provided, this warms the Page 1 OCR cache
    so Tier 2 Smart OCR reuses Page 1 in 0.00s instead of scanning Page 1 twice.
    """
    if not is_full_ocr_available():
        return ""

    if page_width is not None and page_height is not None:
        words = extract_words_ocr(
            pdf_path,
            page_index,
            page_width,
            page_height,
            dpi=dpi,
            use_khmer_ocr=use_khmer_ocr,
        )
        if not words:
            return ""
        words.sort(key=lambda w: (w['top'], w['x0']))
        lines, cur, ct = [], [], words[0]['top']
        for w in words:
            if abs(w['top'] - ct) > 5:
                cur.sort(key=lambda x: x['x0'])
                lines.append(" ".join(x['text'] for x in cur))
                cur = [w]
                ct = w['top']
            else:
                cur.append(w)
        if cur:
            cur.sort(key=lambda x: x['x0'])
            lines.append(" ".join(x['text'] for x in cur))
        return "\n".join(lines)

    import pypdfium2 as pdfium

    with _pdfium_lock:
        pdf_doc = pdfium.PdfDocument(pdf_path)
        try:
            if page_index >= len(pdf_doc):
                return ""
            page = pdf_doc[page_index]
            bitmap = page.render(scale=dpi / 72.0)
            img_np = np.array(bitmap.to_pil())
        finally:
            pdf_doc.close()

    engine = _get_ocr_engine()
    results, _ = engine(img_np)
    if not results:
        return ""

    return "\n".join(text.strip() for _, text, _ in results if text and text.strip())
