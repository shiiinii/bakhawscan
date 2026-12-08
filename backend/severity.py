"""
BakhawScan severity estimation: classical image processing on top of the YOLO detections.

Severity = lesion area / leaf area x 100, the usual definition of disease severity
(percentage of leaf tissue affected), graded on a 0-5 leaf-area rating scale.

Pipeline (all classical digital image processing, no extra training):
  1. Resize + Gaussian blur                      -> noise reduction
  2. Excess Green index (2g - r - b) + Otsu      -> colour-index segmentation of green tissue
  3. Morphological close/open + hole filling     -> clean leaf mask; lesions inside the leaf
                                                    become part of the leaf
  4. Connected components                        -> keep the leaf the detections are on
  5. CIELAB colour difference (Delta E) from the -> pixels whose colour differs from the
     median healthy-leaf colour + Otsu per box      healthy tissue are lesion pixels
  6. Morphological opening + small-blob removal  -> clean lesion mask
  7. Pixel counting                              -> % of leaf area affected

Each lesion pixel is credited to the most confident box covering it, so overlapping
boxes are never counted twice and the app can recompute severity for any
confidence threshold by summing `lesion_area_px` of the boxes it shows.

Run on its own to make a step-by-step figure for the paper:
    python severity.py leaf.jpg --weights weights/best.pt --out figure.png
"""
from __future__ import annotations

import cv2
import numpy as np

ANALYSIS_MAX_SIDE = 800   # work on a smaller copy for speed; areas are ratios so scale cancels out
EXG_MIN, EXG_MAX = 0.02, 0.10   # clamp the Otsu threshold on the Excess Green index
MIN_LEAF_FRACTION = 0.02  # a leaf smaller than 2% of the photo is treated as "not found"
MIN_DELTA_E = 12.0        # colour differences below this are not called lesions (~clearly visible)
MIN_LESION_PX = 4         # remove specks smaller than this (analysis pixels)

# 0-5 leaf-area rating scale (upper bound of % leaf area affected for each grade)
SCALE = [
    (0, 0.0, "No visible lesions"),
    (1, 5.0, "Very mild"),
    (2, 10.0, "Mild"),
    (3, 25.0, "Moderate"),
    (4, 50.0, "Severe"),
    (5, 100.0, "Very severe"),
]


def grade(percent: float) -> dict:
    """Map % leaf area affected to the 0-5 rating scale."""
    if percent <= 0:
        g, label = 0, SCALE[0][2]
    else:
        g, label = next((g, label) for g, upper, label in SCALE[1:] if percent <= upper)
    lo = 0.0 if g <= 1 else SCALE[g - 1][1]
    hi = SCALE[g][1]
    return {"grade": g, "label": label, "range": f"{lo:g}-{hi:g}%" if g else "0%"}


# ---------- step 1-4: leaf mask ----------

def _fill_holes(mask: np.ndarray) -> np.ndarray:
    """Fill enclosed holes (e.g. lesions inside the leaf) with a flood fill from the border."""
    h, w = mask.shape
    padded = np.zeros((h + 2, w + 2), np.uint8)
    padded[1:-1, 1:-1] = mask
    flood = padded.copy()
    cv2.floodFill(flood, np.zeros((h + 4, w + 4), np.uint8), (0, 0), 255)
    holes = cv2.bitwise_not(flood)[1:-1, 1:-1]
    return cv2.bitwise_or(mask, holes)


def excess_green(rgb: np.ndarray) -> np.ndarray:
    """Excess Green index on chromatic coordinates: ExG = 2g - r - b (range -1..2)."""
    f = rgb.astype(np.float32)
    s = f.sum(axis=2) + 1e-6
    r, g, b = f[..., 0] / s, f[..., 1] / s, f[..., 2] / s
    return 2 * g - r - b


def leaf_mask(rgb: np.ndarray, boxes: list[list[float]]) -> tuple[np.ndarray, dict]:
    h, w = rgb.shape[:2]
    exg = excess_green(rgb)
    exg8 = np.clip((exg + 1) / 3 * 255, 0, 255).astype(np.uint8)
    otsu8, _ = cv2.threshold(exg8, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    otsu = otsu8 / 255 * 3 - 1
    # Otsu adapts to lighting; the clamp stops it from splitting a frame-filling leaf in two.
    t = float(np.clip(otsu, EXG_MIN, EXG_MAX))
    green = (exg > t).astype(np.uint8) * 255

    k = max(3, int(round(min(h, w) / 120)) | 1)
    green = cv2.morphologyEx(green, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * k + 1, 2 * k + 1)))
    green = cv2.morphologyEx(green, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
    filled = _fill_holes(green)

    n, labels, stats, _ = cv2.connectedComponentsWithStats(filled, 8)
    if n <= 1:
        return np.zeros((h, w), np.uint8), {"exg_threshold": t}
    box_mask = np.zeros((h, w), bool)
    for x1, y1, x2, y2 in boxes:
        box_mask[int(y1):int(np.ceil(y2)), int(x1):int(np.ceil(x2))] = True
    # Pick the component with the most area, giving extra weight to area under detections,
    # so a big green background leaf does not win over the leaf that has the spots.
    best, best_score = 0, -1.0
    for i in range(1, n):
        area = stats[i, cv2.CC_STAT_AREA]
        overlap = np.count_nonzero((labels == i) & box_mask) if boxes else 0
        score = area + 3 * overlap
        if score > best_score:
            best, best_score = i, score
    mask = (labels == best).astype(np.uint8) * 255
    return mask, {"exg_threshold": round(t, 4)}


# ---------- step 5-6: lesion mask ----------

def to_lab(rgb: np.ndarray) -> np.ndarray:
    """CIELAB with L in 0-100 and a, b roughly -128..127 (float), so Delta E is in standard units."""
    return cv2.cvtColor(rgb.astype(np.float32) / 255.0, cv2.COLOR_RGB2LAB)


def analyze(rgb_full: np.ndarray, detections: list[dict]) -> dict:
    """
    rgb_full: H x W x 3 uint8 RGB image (same size the detection boxes refer to).
    detections: dicts with "box" [x1,y1,x2,y2] in pixels, sorted by confidence (highest first).
    Adds "lesion_area_px" and "lesion_polygons" to every detection (in place) and
    returns the leaf-level information.
    """
    H, W = rgb_full.shape[:2]
    scale = min(1.0, ANALYSIS_MAX_SIDE / max(H, W))
    rgb = cv2.resize(rgb_full, (round(W * scale), round(H * scale)), interpolation=cv2.INTER_AREA) if scale < 1 else rgb_full.copy()
    rgb = cv2.GaussianBlur(rgb, (5, 5), 0)
    h, w = rgb.shape[:2]
    boxes = [[max(0, d["box"][0] * scale), max(0, d["box"][1] * scale), min(w, d["box"][2] * scale), min(h, d["box"][3] * scale)] for d in detections]

    leaf, info = leaf_mask(rgb, boxes)
    leaf_px = int(np.count_nonzero(leaf))
    found = leaf_px >= MIN_LEAF_FRACTION * h * w
    for d in detections:
        d["lesion_area_px"] = 0
        d["lesion_polygons"] = []
    if not found:
        return {"leaf_found": False, "leaf_area_px": 0, "leaf_polygon": [], "analysis_scale": round(scale, 5),
                "reference_lab": None, **info}

    # Lesions may sit on the leaf edge (not enclosed, so not hole-filled). The convex hull
    # of the leaf limits where they can be, so background inside a box is not counted.
    contours, _ = cv2.findContours(leaf, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    outline = max(contours, key=cv2.contourArea)
    hull = np.zeros_like(leaf)
    cv2.fillPoly(hull, [cv2.convexHull(outline)], 255)

    lab = to_lab(rgb)
    in_boxes = np.zeros((h, w), bool)
    for x1, y1, x2, y2 in boxes:
        in_boxes[int(y1):int(np.ceil(y2)), int(x1):int(np.ceil(x2))] = True
    healthy = (leaf > 0) & ~in_boxes
    if np.count_nonzero(healthy) < 50:
        healthy = leaf > 0
    ref = np.median(lab[healthy], axis=0)
    delta_e = np.linalg.norm(lab - ref, axis=2)  # CIE76 colour difference from healthy tissue

    claimed = np.zeros((h, w), bool)
    open_k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    for d, (x1, y1, x2, y2) in zip(detections, boxes):
        xa, ya, xb, yb = int(x1), int(y1), int(np.ceil(x2)), int(np.ceil(y2))
        if xb - xa < 2 or yb - ya < 2:
            continue
        region = hull[ya:yb, xa:xb] > 0
        if np.count_nonzero(region) < 4:
            continue
        de = delta_e[ya:yb, xa:xb]
        vals = np.clip(de[region], 0, 100)
        otsu, _ = cv2.threshold((vals * 2.55).astype(np.uint8).reshape(-1, 1), 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        t = max(MIN_DELTA_E, otsu / 2.55)
        lesion = ((de > t) & region).astype(np.uint8) * 255
        lesion = cv2.morphologyEx(lesion, cv2.MORPH_OPEN, open_k)
        n, lab_cc, st, _ = cv2.connectedComponentsWithStats(lesion, 8)
        for i in range(1, n):
            if st[i, cv2.CC_STAT_AREA] < MIN_LESION_PX:
                lesion[lab_cc == i] = 0
        own = (lesion > 0) & ~claimed[ya:yb, xa:xb]
        claimed[ya:yb, xa:xb] |= own
        d["lesion_area_px"] = int(np.count_nonzero(own))
        if d["lesion_area_px"]:
            cs, _ = cv2.findContours(own.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            d["lesion_polygons"] = [
                [[round((xa + p[0][0] + 0.5) / scale, 1), round((ya + p[0][1] + 0.5) / scale, 1)] for p in cv2.approxPolyDP(c, 0.8, True)]
                for c in cs if len(c) >= 3
            ]

    # Final leaf area = leaf mask plus any edge lesions found inside the hull.
    leaf_final = (leaf > 0) | claimed
    leaf_px = int(np.count_nonzero(leaf_final))
    poly = cv2.approxPolyDP(outline, 1.5, True)
    return {
        "leaf_found": True,
        "leaf_area_px": leaf_px,
        "leaf_polygon": [[round((p[0][0] + 0.5) / scale, 1), round((p[0][1] + 0.5) / scale, 1)] for p in poly],
        "analysis_scale": round(scale, 5),
        "reference_lab": [round(float(v), 1) for v in ref],
        **info,
        "_masks": {"rgb": rgb, "leaf": leaf_final, "lesion": claimed, "delta_e": delta_e, "exg": excess_green(rgb)},
    }


def summarize(leaf: dict, detections: list[dict], conf: float) -> dict:
    """Severity for the detections at or above `conf` (the app recomputes this for its own threshold)."""
    if not leaf["leaf_found"]:
        return {"available": False, "reason": "Leaf could not be separated from the background.", "confidence_threshold": conf}
    lesion = sum(d["lesion_area_px"] for d in detections if d["confidence"] >= conf)
    pct = 100 * lesion / leaf["leaf_area_px"]
    return {"available": True, "confidence_threshold": conf, "lesion_area_px": lesion,
            "leaf_area_px": leaf["leaf_area_px"], "percent_leaf_area": round(pct, 2), **grade(pct)}


# ---------- figure for the paper ----------

def debug_figure(leaf: dict, detections: list[dict], path: str) -> None:
    m = leaf["_masks"]
    rgb = m["rgb"]
    h, w = rgb.shape[:2]
    s = leaf["analysis_scale"]

    def label(img, text):
        img = img.copy()
        cv2.rectangle(img, (0, 0), (w, 28), (255, 255, 255), -1)
        cv2.putText(img, text, (8, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (20, 20, 20), 1, cv2.LINE_AA)
        return img

    boxes = rgb.copy()
    for d in detections:
        x1, y1, x2, y2 = [int(v * s) for v in d["box"]]
        cv2.rectangle(boxes, (x1, y1), (x2, y2), (255, 0, 0), 2)
    exg = cv2.applyColorMap(cv2.normalize(m["exg"], None, 0, 255, cv2.NORM_MINMAX).astype(np.uint8), cv2.COLORMAP_SUMMER)[..., ::-1]
    leafv = np.where(m["leaf"][..., None], rgb, (rgb * 0.25).astype(np.uint8))
    de = cv2.applyColorMap(np.clip(m["delta_e"] * 2.55, 0, 255).astype(np.uint8), cv2.COLORMAP_INFERNO)[..., ::-1]
    over = rgb.copy()
    over[m["lesion"]] = (0.4 * over[m["lesion"]] + 0.6 * np.array([255, 0, 255])).astype(np.uint8)
    cs, _ = cv2.findContours(m["leaf"].astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    cv2.drawContours(over, cs, -1, (0, 255, 255), 2)
    sev = summarize(leaf, detections, 0.0)
    panels = [label(rgb, "1. Input"), label(boxes, "2. YOLO detections"), label(exg, "3. Excess Green index"),
              label(leafv, "4. Leaf mask (Otsu+morphology)"), label(de, "5. Delta E from healthy colour"),
              label(over, f"6. Lesions: {sev.get('percent_leaf_area', 0)}% of leaf, grade {sev.get('grade', '-')}")]
    grid = np.vstack([np.hstack(panels[:3]), np.hstack(panels[3:])])
    cv2.imwrite(path, grid[..., ::-1])


if __name__ == "__main__":
    import argparse
    from pathlib import Path

    from PIL import Image, ImageOps

    ap = argparse.ArgumentParser(description="Make a step-by-step severity figure for one image.")
    ap.add_argument("image")
    ap.add_argument("--weights", default=str(Path(__file__).resolve().parent / "weights" / "best.pt"))
    ap.add_argument("--conf", type=float, default=0.25)
    ap.add_argument("--out", default="severity_steps.png")
    a = ap.parse_args()

    from ultralytics import YOLO
    img = np.array(ImageOps.exif_transpose(Image.open(a.image)).convert("RGB"))
    res = YOLO(a.weights).predict(img, conf=a.conf, verbose=False)[0]
    dets = [{"class_name": res.names[int(k)], "confidence": float(c), "box": [float(v) for v in b]}
            for b, c, k in zip(res.boxes.xyxy.cpu().numpy(), res.boxes.conf.cpu().numpy(), res.boxes.cls.cpu().numpy())
            if res.names[int(k)] != "Healthy_leaves"]
    dets.sort(key=lambda d: d["confidence"], reverse=True)
    leaf = analyze(img, dets)
    if not leaf["leaf_found"]:
        raise SystemExit("Leaf not found in this image.")
    debug_figure(leaf, dets, a.out)
    print(summarize(leaf, dets, a.conf))
    print("Saved", a.out)
