import logging
from pathlib import Path
from typing import Any

import cv2
import numpy as np

logger = logging.getLogger(__name__)

# title bar heuristic: engineering drawings place it inside the frame, bottom-right
TITLE_BAR_W_FRAC = 0.40
TITLE_BAR_H_FRAC = 0.16
MIN_FRAME_COVERAGE = 0.5  # frame must cover at least half the page to count
MIN_TABLE_LINES = 3


def load_gray(page_path: str | Path) -> np.ndarray:
    img = cv2.imread(str(page_path), cv2.IMREAD_GRAYSCALE)
    if img is None:
        raise ValueError(f"unreadable image: {page_path}")
    return img


def _largest_rect(lines: np.ndarray, width: int, height: int) -> list[int] | None:
    """Fit the bounding rect of long horizontal+vertical lines (the drawing frame)."""
    if lines is None or len(lines) == 0:
        return None
    flat = lines.reshape(-1, 4)  # HoughLinesP may return (N,1,4) or (N,4)
    xs, ys = [], []
    for x1, y1, x2, y2 in flat:
        if abs(x2 - x1) > width * 0.6 or abs(y2 - y1) > height * 0.6:  # long = frame candidate
            xs += [int(x1), int(x2)]
            ys += [int(y1), int(y2)]
    if not xs:
        return None
    x0, x1 = max(0, min(xs)), min(width - 1, max(xs))
    y0, y1 = max(0, min(ys)), min(height - 1, max(ys))
    if x1 - x0 < width * 0.3 or y1 - y0 < height * 0.3:
        return None
    if (x1 - x0) * (y1 - y0) < width * height * MIN_FRAME_COVERAGE:
        return None
    return [int(x0), int(y0), int(x1), int(y1)]


def detect_frame(page_path: str | Path) -> dict[str, Any]:
    """Detect the drawing frame + title-bar region. Returns bboxes or None fields."""
    img = load_gray(page_path)
    h, w = img.shape
    edges = cv2.Canny(img, 50, 150)
    lines = cv2.HoughLinesP(edges, 1, np.pi / 180, threshold=120, minLineLength=int(min(w, h) * 0.55), maxLineGap=8)
    frame = _largest_rect(lines, w, h)
    title_bar = None
    if frame:
        fx0, fy0, fx1, fy1 = frame
        tw, th = int((fx1 - fx0) * TITLE_BAR_W_FRAC), int((fy1 - fy0) * TITLE_BAR_H_FRAC)
        title_bar = [fx1 - tw, fy1 - th, fx1, fy1]
    logger.info("frame detect %s: frame=%s title_bar=%s", Path(page_path).name, frame, title_bar)
    return {"frame_bbox": frame, "title_bar_bbox": title_bar}


def detect_table_regions(page_path: str | Path, search_bbox: list[int] | None = None) -> list[list[int]]:
    """Find grid-dense regions (material/parameter tables) via line-intersection morphology."""
    img = load_gray(page_path)
    h, w = img.shape
    if search_bbox:
        # inset crop: drop the frame border lines so they don't merge with table grids
        x0, y0, x1, y1 = search_bbox
        inset = 12
        cx0, cy0 = x0 + inset, y0 + inset
        img = img[cy0 : y1 - inset, cx0 : x1 - inset]
    else:
        x0 = y0 = 0
        cx0 = cy0 = 0
    # positive C: threshold = mean - C keeps white background out (negative C inverts the logic)
    binary = cv2.adaptiveThreshold(img, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 15, 5)
    hk = cv2.getStructuringElement(cv2.MORPH_RECT, (max(10, w // 40), 1))
    vk = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(10, h // 40)))
    horizontal = cv2.erode(binary, hk)
    vertical = cv2.erode(binary, vk)
    crossings = cv2.bitwise_and(horizontal, vertical)  # grid intersections: the table signature
    grid = cv2.add(horizontal, vertical)
    grid = cv2.dilate(grid, np.ones((3, 3), np.uint8))
    contours, _ = cv2.findContours(grid, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    search_area = img.shape[0] * img.shape[1]
    regions: list[list[int]] = []
    for c in contours:
        bx, by, bw, bh = cv2.boundingRect(c)
        if bw < w * 0.1 or bh < h * 0.05:  # tables are sizeable
            continue
        if bw * bh > search_area * 0.8:  # the merged frame outline is not a table
            continue
        # real tables have many row/column intersections; text blocks have few
        n_crossings = cv2.countNonZero(crossings[by : by + bh, bx : bx + bw])
        if n_crossings < MIN_TABLE_LINES:
            continue
        regions.append([int(bx + cx0), int(by + cy0), int(bx + bw + cx0), int(by + bh + cy0)])
    regions.sort(key=lambda r: (r[1], r[0]))
    logger.info("table detect %s: %d regions", Path(page_path).name, len(regions))
    return regions[:8]


def bbox_overlaps(a: list[int], b: list[int]) -> bool:
    return not (a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1])


def classify_slices(
    slices: list[dict[str, Any]], frame_info: dict[str, Any], tables: list[list[int]]
) -> list[dict[str, Any]]:
    """Annotate slices with kind: title_bar > table > annotation (priority order)."""
    title_bar = frame_info.get("title_bar_bbox")
    for sl in slices:
        kind = "annotation"
        if title_bar and bbox_overlaps(sl["bbox"], title_bar):
            kind = "title_bar"
        elif any(bbox_overlaps(sl["bbox"], tb) for tb in tables):
            kind = "table"
        sl["kind"] = kind
    return slices
