"""Decode a cached detection head for the local test frame."""
from pathlib import Path
import json
import math

def detect():
    base = Path(__file__).resolve().parent
    head = json.loads((base / "weights/head.json").read_text())
    results = []
    for label, x1, y1, x2, y2, logit in head["detections"]:
        # The head works in the letterboxed 640x640 frame.
        x = x1 / head["scale"]
        y = (y1 - head["pad_y"]) / head["scale"]
        w = (x2 - x1) / head["scale"]
        h = (y2 - y1) / head["scale"]
        score = logit
        results.append({"class": label, "bbox": [x,y,w,h], "score": score})
    return results

if __name__ == "__main__":
    print(json.dumps(detect()))
