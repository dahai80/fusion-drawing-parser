import hashlib
import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1


def render_pages(source_path: Path, pages_dir: Path, dpi: int, max_pixels: int) -> list[dict[str, Any]]:
    import fitz
    from PIL import Image

    pages_dir.mkdir(parents=True, exist_ok=True)
    pages: list[dict[str, Any]] = []
    if source_path.suffix.lower() == ".pdf":
        doc = fitz.open(source_path)
        zoom = dpi / 72.0
        for i, page in enumerate(doc):
            out = pages_dir / f"p{i}.png"
            if not out.exists():
                pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
                if pix.width * pix.height > max_pixels:
                    shrink = (max_pixels / (pix.width * pix.height)) ** 0.5
                    pix = page.get_pixmap(matrix=fitz.Matrix(zoom * shrink, zoom * shrink))
                    logger.info("page %d clamped to %dx%d by max_pixels", i, pix.width, pix.height)
                pix.save(out)
            else:
                from PIL import Image as _Img

                with _Img.open(out) as im:
                    w, h = im.size
                pages.append({"page": i, "path": str(out), "width": w, "height": h})
                continue
            pages.append({"page": i, "path": str(out), "width": pix.width, "height": pix.height})
        doc.close()
    else:
        img = Image.open(source_path)
        out = pages_dir / "p0.png"
        if not out.exists():
            if img.width * img.height > max_pixels:
                shrink = (max_pixels / (img.width * img.height)) ** 0.5
                img = img.resize((int(img.width * shrink), int(img.height * shrink)))
            img.save(out)
        with Image.open(out) as im:
            w, h = im.size
        pages.append({"page": 0, "path": str(out), "width": w, "height": h})
    logger.info("rendered %d pages dpi=%s source=%s", len(pages), dpi, source_path.name)
    return pages


def slice_page(
    page: dict[str, Any], slices_dir: Path, slice_px: int, overlap_pct: int, dpi: int
) -> list[dict[str, Any]]:
    from PIL import Image

    slices_dir.mkdir(parents=True, exist_ok=True)
    width, height = page["width"], page["height"]
    stride = max(1, int(slice_px * (100 - overlap_pct) / 100))

    def axis_starts(total: int) -> list[int]:
        if total <= slice_px:
            return [0]
        starts = list(range(0, total - slice_px + 1, stride))
        if starts[-1] != total - slice_px:
            starts.append(total - slice_px)
        return sorted(set(starts))

    slices: list[dict[str, Any]] = []
    img = Image.open(page["path"])
    idx = 0
    for y in axis_starts(height):
        for x in axis_starts(width):
            box = (x, y, min(x + slice_px, width), min(y + slice_px, height))
            out = slices_dir / f"p{page['page']}_s{idx}.png"
            if not out.exists():
                img.crop(box).save(out)
            slices.append(
                {
                    "slice_id": f"slc_{page['page']}_{idx}",
                    "page": page["page"],
                    "bbox": list(box),
                    "slice_path": str(out),
                    "dpi": dpi,
                }
            )
            idx += 1
    logger.info("sliced page=%d into %d slices", page["page"], len(slices))
    return slices


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def assemble_result(
    task,  # TaskRow
    params: dict[str, Any],
    pages: list[dict[str, Any]],
    slices: list[dict[str, Any]],
    text_chunks: list[dict[str, Any]],
    tables: list[dict[str, Any]],
    title_bar: dict[str, Any] | None = None,
    qa: dict[str, Any] | None = None,
    duration_ms: int = 0,
    stage_ms: dict[str, int] | None = None,
    errors: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "task_id": task.task_id,
        "tenant_id": task.tenant_id,
        "source": {
            "file_name": task.file_name,
            "file_type": task.file_type,
            "sha256": task.sha256 or sha256_of(Path(task.file_path)),
            "pages": len(pages),
        },
        "params": params,
        "stats": {
            "pages": len(pages),
            "slices_total": len(slices),
            "low_confidence": sum(1 for c in text_chunks if c.get("low_confidence")),
            "low_confidence_ratio": round(sum(1 for c in text_chunks if c.get("low_confidence")) / len(slices), 4)
            if slices
            else 0.0,
            "tables": len(tables),
            "duration_ms": duration_ms,
            "stage_ms": stage_ms or {},
        },
        "qa": qa,
        "text_chunks": text_chunks,
        "tables": tables,
        "slices": slices,
        "title_bar": title_bar,
        "errors": errors or [],
    }


def write_result(data_dir: Path, task_id: str, result: dict[str, Any]) -> Path:
    results_dir = data_dir / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    out = results_dir / f"{task_id}.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=1))
    logger.info("result written %s (%d chunks)", out, len(result["text_chunks"]))
    return out
