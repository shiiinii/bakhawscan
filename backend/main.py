"""
BakhawScan backend - FastAPI wrapper around the trained YOLOv8n model.

Run from this folder (with your virtual environment activated):
    uvicorn main:app --host 0.0.0.0 --port 8000

Endpoints
    GET  /health    -> model status and class names
    POST /predict   -> form field "file" (an image); returns boxes in pixels of that image

Optional settings (environment variables)
    MODEL_PATH       path to the weights        (default: weights/best.pt)
    CONF_FLOOR       lowest confidence returned (default: 0.10, the app's slider minimum)
    NMS_IOU          overlap limit for NMS      (default: 0.5, removes duplicate boxes)
    IMGSZ            inference image size       (default: 640, same as training)
    MAX_DET          most boxes per image       (default: 300)
    HIDE_CLASSES     classes not returned       (default: Healthy_leaves)
    ALLOWED_ORIGINS  comma-separated origins    (default: * = any, fine for local testing)
    SEVERITY_CONF    threshold for the summary  (default: 0.25, same as the app)

Severity (see severity.py): every detection also gets "lesion_area_px" and "lesion_polygons",
and the response has "leaf" (leaf mask outline and area) and "severity" (% of leaf area
affected and a 0-5 grade). The app recomputes severity for its own threshold from these.
"""
import io
import logging
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

try:  # works both as "uvicorn main:app" (inside backend/) and "uvicorn backend.main:app"
    import severity
except ImportError:
    from backend import severity

BASE = Path(__file__).resolve().parent
MODEL_PATH = Path(os.getenv("MODEL_PATH", BASE / "weights" / "best.pt"))
CONF_FLOOR = float(os.getenv("CONF_FLOOR", "0.10"))
NMS_IOU = float(os.getenv("NMS_IOU", "0.5"))
IMGSZ = int(os.getenv("IMGSZ", "640"))
MAX_DET = int(os.getenv("MAX_DET", "300"))
HIDE = {c.strip() for c in os.getenv("HIDE_CLASSES", "Healthy_leaves").split(",") if c.strip()}
ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",") if o.strip()]
SEVERITY_CONF = float(os.getenv("SEVERITY_CONF", "0.25"))
MAX_BYTES = 15 * 1024 * 1024

state = {"model": None, "device": "cpu"}
lock = threading.Lock()  # the live camera can send overlapping requests; run them one at a time


@asynccontextmanager
async def lifespan(app: FastAPI):
    import torch
    from ultralytics import YOLO

    if not MODEL_PATH.exists():
        raise RuntimeError(f"Model file not found: {MODEL_PATH}")
    state["device"] = 0 if torch.cuda.is_available() else "cpu"
    state["model"] = YOLO(str(MODEL_PATH))
    # warm-up so the first real request is not slow
    state["model"].predict(Image.new("RGB", (IMGSZ, IMGSZ)), imgsz=IMGSZ, device=state["device"], verbose=False)
    print(f"Model loaded: {MODEL_PATH.name} on {'GPU' if state['device'] == 0 else 'CPU'}; classes: {state['model'].names}")
    yield


app = FastAPI(title="BakhawScan API", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ORIGINS,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


@app.get("/health")
def health():
    m = state["model"]
    return {
        "status": "ok" if m is not None else "loading",
        "model": MODEL_PATH.name,
        "device": "gpu" if state["device"] == 0 else "cpu",
        "classes": list(m.names.values()) if m is not None else [],
        "returned_classes_exclude": sorted(HIDE),
    }


# Plain "def" (not async): FastAPI runs it in a worker thread, so inference does not block the server.
@app.post("/predict")
def predict(file: UploadFile = File(...)):
    data = file.file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise HTTPException(status_code=413, detail="Image is larger than 15 MB.")
    try:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    except (UnidentifiedImageError, OSError, ImportError, ValueError):
        # ImportError: newer ultralytics patches Image.open and tries an optional HEIC
        # plugin on unreadable files, which turned a bad upload into a server error.
        raise HTTPException(status_code=400, detail="The file is not a readable image.")

    w, h = img.size
    with lock:
        result = state["model"].predict(
            img, conf=CONF_FLOOR, iou=NMS_IOU, imgsz=IMGSZ,
            max_det=MAX_DET, device=state["device"], verbose=False,
        )[0]

    names = result.names
    detections = []
    if result.boxes is not None and len(result.boxes):
        xyxy = result.boxes.xyxy.cpu().numpy()
        conf = result.boxes.conf.cpu().numpy()
        cls = result.boxes.cls.cpu().numpy().astype(int)
        for (x1, y1, x2, y2), c, k in zip(xyxy, conf, cls):
            name = names[int(k)]
            if name in HIDE:
                continue
            detections.append({
                "class_name": name,
                "confidence": round(float(c), 4),
                "box": [round(float(x1), 1), round(float(y1), 1), round(float(x2), 1), round(float(y2), 1)],
            })
    detections.sort(key=lambda d: d["confidence"], reverse=True)

    # Classical image processing step: leaf + lesion segmentation -> % of leaf area affected.
    try:
        leaf = severity.analyze(np.asarray(img), detections)
        leaf.pop("_masks", None)
        sev = severity.summarize(leaf, detections, SEVERITY_CONF)
    except Exception:  # severity must never break detection
        logging.exception("Severity analysis failed")
        for d in detections:
            d.setdefault("lesion_area_px", 0)
            d.setdefault("lesion_polygons", [])
        leaf = {"leaf_found": False, "leaf_area_px": 0, "leaf_polygon": []}
        sev = {"available": False, "reason": "Severity analysis failed for this image.", "confidence_threshold": SEVERITY_CONF}
    return {"image_width": w, "image_height": h, "detections": detections, "leaf": leaf, "severity": sev}
