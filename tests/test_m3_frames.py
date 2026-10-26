import time

import fitz
import pytest
from conftest import TENANT_A, FakeIdentity, auth_headers
from fastapi.testclient import TestClient

from fusion_drawing_parser.api.app import build_app
from fusion_drawing_parser.config import AppConfig, ServerConfig, SliceConfig, WorkerConfig
from fusion_drawing_parser.pipeline import classify_slices, detect_frame, detect_table_regions
from fusion_drawing_parser.tasks import states
from fusion_drawing_parser.worker.ocr import OcrClient


def draw_drawing(width=1600, height=1200):
    """Build the synthetic engineering drawing; returns the fitz Document."""
    import fitz

    doc = fitz.open()
    page = doc.new_page(width=width, height=height)
    # outer frame
    page.draw_rect(fitz.Rect(40, 40, width - 40, height - 40), color=(0, 0, 0), width=2)
    # title-bar grid (bottom-right): 3 cols x 2 rows inside a 480x160 box
    tb_x, tb_y = width - 520, height - 200
    page.draw_rect(fitz.Rect(tb_x, tb_y, width - 40, height - 40), color=(0, 0, 0), width=1)
    for i in range(1, 3):
        page.draw_line((tb_x + i * 160, tb_y), (tb_x + i * 160, height - 40), color=(0, 0, 0), width=1)
    page.draw_line((tb_x, tb_y + 80), (width - 40, tb_y + 80), color=(0, 0, 0), width=1)
    page.insert_text((tb_x + 10, tb_y + 50), "PROJ-A", fontsize=14)
    page.insert_text((tb_x + 170, tb_y + 50), "DWG-102", fontsize=14)
    # material table (top-left): 3 cols x 4 rows
    tbl_x, tbl_y = 80, 80
    page.draw_rect(fitz.Rect(tbl_x, tbl_y, tbl_x + 600, tbl_y + 200), color=(0, 0, 0), width=1)
    for i in range(1, 3):
        page.draw_line((tbl_x + i * 200, tbl_y), (tbl_x + i * 200, tbl_y + 200), color=(0, 0, 0), width=1)
    for j in range(1, 4):
        page.draw_line((tbl_x, tbl_y + j * 50), (tbl_x + 600, tbl_y + j * 50), color=(0, 0, 0), width=1)
    page.insert_text((tbl_x + 10, tbl_y + 40), "KL-5 300x600", fontsize=12)
    return doc


RENDER_ZOOM = 2  # make_drawing_image renders at 2x: 1pt -> 2px


def make_drawing_png(path, width=1600, height=1200):
    doc = draw_drawing(width, height)
    pix = doc[0].get_pixmap(matrix=fitz.Matrix(RENDER_ZOOM, RENDER_ZOOM))
    pix.save(path)
    doc.close()


def make_drawing_pdf_bytes(width=1600, height=1200) -> bytes:
    doc = draw_drawing(width, height)
    data = doc.tobytes()
    doc.close()
    return data


class TestFrameDetection:
    @pytest.fixture()
    def drawing(self, tmp_path):
        img = tmp_path / "drawing.png"
        make_drawing_png(img)
        return img

    def test_detect_frame_finds_frame_and_title_bar(self, drawing):
        info = detect_frame(drawing)
        assert info["frame_bbox"] is not None
        fx0, fy0, fx1, fy1 = info["frame_bbox"]
        assert fx0 <= 100 and fy0 <= 100  # drawn frame at (40,40)pt -> (80,80)px at 2x
        assert fx1 >= 3120 and fy1 >= 2320  # frame bottom-right at (1560,1160)pt -> (3120,2320)px
        tb = info["title_bar_bbox"]
        assert tb is not None
        assert tb[0] > fx0 and tb[3] <= fy1 + 5  # inside frame, bottom-right

    def test_detect_table_regions_finds_grid(self, drawing):
        regions = detect_table_regions(drawing)
        assert regions, "table region not detected"
        tx0, ty0, tx1, ty1 = regions[0]
        # top-left table area (80,80)pt -> (160,160)px
        assert tx0 < 500 and ty0 < 500
        assert (tx1 - tx0) > 600 and (ty1 - ty0) > 200

    def test_classify_slices_marks_kinds(self, drawing):
        info = detect_frame(drawing)
        tables = detect_table_regions(drawing, info.get("frame_bbox"))
        slices = [
            {"slice_id": "slc_0_0", "page": 0, "bbox": [0, 0, 800, 600], "slice_path": "", "dpi": 200},
            {"slice_id": "slc_0_1", "page": 0, "bbox": [2000, 1800, 3200, 2400], "slice_path": "", "dpi": 200},
            {"slice_id": "slc_0_2", "page": 0, "bbox": [160, 160, 1360, 560], "slice_path": "", "dpi": 200},
        ]
        classified = classify_slices(slices, info, tables)
        kinds = {s["slice_id"]: s["kind"] for s in classified}
        assert kinds["slc_0_1"] == "title_bar"  # bottom-right slice overlaps title bar
        assert kinds["slc_0_2"] == "table"  # exact table region
        assert kinds["slc_0_0"] in ("annotation", "table", "title_bar")


class TableTitleOcr(OcrClient):
    def __init__(self):
        self.table_calls = 0
        self.title_calls = 0

    async def recognize(self, slice_meta, params):
        return f"text {slice_meta['slice_id']}", 0.9, slice_meta.get("kind", "annotation")

    async def recognize_table(self, slice_meta, params):
        self.table_calls += 1
        table = {"header": ["member", "section"], "rows": [["KL-5", "300x600"], [None, None]]}
        return table, 0.85

    async def recognize_title_bar(self, slice_meta, params):
        self.title_calls += 1
        return {"project_name": "PROJ-A", "drawing_no": "DWG-102", "version": None}, 0.95


def wait_done(client, task_id, headers, timeout_s=15.0):
    deadline = time.time() + timeout_s
    body = {}
    while time.time() < deadline:
        body = client.get(f"/v1/tasks/{task_id}", headers=headers).json()
        if body["status"] in states.TERMINAL_STATES:
            return body
        time.sleep(0.05)
    raise TimeoutError(f"task not terminal: {body.get('status')}")


def test_end_to_end_table_and_title_bar(tmp_path):
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    pdf = inputs / "drawing.pdf"
    pdf.write_bytes(make_drawing_pdf_bytes(width=2000, height=1400))
    cfg = AppConfig(
        server=ServerConfig(port=11491),
        data_dir=tmp_path / "data",
        allowed_input_dirs=[inputs],
        worker=WorkerConfig(concurrency=1),
        slice=SliceConfig(px=800, overlap_pct=10),
    )
    app = build_app(cfg, ocr=TableTitleOcr())
    fi = FakeIdentity()
    fi.bind("tok-alpha", TENANT_A)
    app.state.identity_client = fi
    for mw in app.user_middleware:
        if getattr(mw.cls, "__name__", "") == "TenantMiddleware":
            mw.kwargs["verify_jwt"] = fi.verify
            break
    app.middleware_stack = None
    app.build_middleware_stack()
    headers = auth_headers("tok-alpha", TENANT_A)
    with TestClient(app) as client:
        task_id = client.post("/v1/parse", json={"file_path": str(pdf)}, headers=headers).json()["task_id"]
        final = wait_done(client, task_id, headers)
        assert final["status"] == "done", final.get("errors")
        data = client.get(f"/v1/tasks/{task_id}/result", headers=headers).json()
        assert data["tables"], "no table extracted"
        assert data["tables"][0]["table_json"]["rows"][0] == ["KL-5", "300x600"]
        assert None in data["tables"][0]["table_json"]["rows"][1], "unreadable cell must stay null"
        assert data["tables"][0]["ocr_confidence"] == 0.85
        assert data["title_bar"] is not None
        assert data["title_bar"]["fields"]["drawing_no"] == "DWG-102"
        kinds = {c["kind"] for c in data["text_chunks"]}
        assert "table" in kinds or "title_bar" in kinds
