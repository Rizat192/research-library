"""Second reader for scans: PP-OCRv6 (Cyrillic) on ONNX. It finds and reads lines on its own, so it errs in other places than Tesseract."""

from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass
from pathlib import Path

from research_kb.config import CACHE_DIR, HTTP_USER_AGENT

MODEL_PATH = CACHE_DIR / "ocr" / "cyrillic_rec.onnx"
MODEL_URL = (
    "https://huggingface.co/metrika-labs/PP-OCRv6_medium_rec_cyrillic_onnx/resolve/"
    "ec1ce04049f2ef20125e9d0b2f38177b2a87d79e/inference.onnx"
)
MODEL_SHA256 = "7783d40db0a9a09a6c8bdd35bc707132b1308d6ad03e03e5ec174b8c14ca0920"
HEIGHT = 48  # the model reads strips of this height
PIECE = 600  # long lines are cut at blanks into pieces of this width

_lock = threading.Lock()
_engines = None


@dataclass
class Char:
    text: str
    score: float
    x: float  # place on the page, pixels
    y: float


@dataclass
class Line:
    box: tuple[float, float, float, float]
    chars: list[Char]

    @property
    def text(self) -> str:
        return "".join(c.text for c in self.chars)


def ensure_model() -> Path:
    """The model file (63 MB, once), checked against its known hash."""
    import httpx

    if not MODEL_PATH.exists():
        MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
        part = MODEL_PATH.with_suffix(".part")
        digest = hashlib.sha256()
        with httpx.stream("GET", MODEL_URL, headers={"User-Agent": HTTP_USER_AGENT}, follow_redirects=True, timeout=120) as r:
            r.raise_for_status()
            with part.open("wb") as f:
                for block in r.iter_bytes(1 << 20):
                    digest.update(block)
                    f.write(block)
        if digest.hexdigest() != MODEL_SHA256:
            part.unlink()
            raise RuntimeError("The downloaded recognition model is damaged; try again.")
        part.replace(MODEL_PATH)
    return MODEL_PATH


def _load():
    global _engines
    with _lock:
        if _engines is None:
            import onnxruntime as ort
            from rapidocr import RapidOCR

            detector = RapidOCR(params={"Global.use_cls": False, "Global.use_rec": False, "Global.max_side_len": 3000, "Global.log_level": "error"})
            # bytes, not a path: the library may live in a folder with non-Latin letters
            options = ort.SessionOptions()
            options.log_severity_level = 3
            session = ort.InferenceSession(ensure_model().read_bytes(), options, providers=["CPUExecutionProvider"])
            chars = ["", *session.get_modelmeta().custom_metadata_map["character"].splitlines(), " "]
            _engines = detector, session, chars
    return _engines


def _strip(img, quad):
    """The line inside a four-corner box, straightened and scaled to the model's height."""
    import cv2
    import numpy as np

    w = max(np.linalg.norm(quad[1] - quad[0]), np.linalg.norm(quad[2] - quad[3]))
    h = max(np.linalg.norm(quad[3] - quad[0]), np.linalg.norm(quad[2] - quad[1]))
    width = max(8, round(w * HEIGHT / max(h, 1)))
    target = np.float32([[0, 0], [width, 0], [width, HEIGHT], [0, HEIGHT]])
    warp = cv2.getPerspectiveTransform(np.float32(quad), target)
    return cv2.warpPerspective(img, warp, (width, HEIGHT), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)


def _pieces(strip) -> list[tuple[int, int, bool]]:
    """(from, to, whether a space comes before) of every piece, cut at the widest blank."""
    import cv2
    import numpy as np

    gray = cv2.cvtColor(strip, cv2.COLOR_BGR2GRAY).astype(int)
    blank = (np.abs(gray - np.median(gray)) > 60).sum(axis=0) == 0
    out, x, width, spaced = [], 0, strip.shape[1], False
    while width - x > PIECE:
        best, run, cut, runs = 0, 0, x + PIECE, [1]
        for i in range(x + PIECE // 3, x + PIECE + 1):
            if i < x + PIECE and blank[i]:
                run += 1
                continue
            if run:
                runs.append(run)
            if run > best:
                best, cut = run, i - run // 2
            run = 0
        out.append((x, cut, spaced))
        x, spaced = cut, best >= max(5, 1.8 * sorted(runs)[len(runs) // 2])  # wider than between letters
    return [*out, (x, width, spaced)]


def read_lines(img) -> list[Line]:
    """Lines of a page picture (BGR array) from top to bottom."""
    import numpy as np

    detector, session, chars = _load()
    found = detector(img, use_rec=False)
    if found.boxes is None or not len(found.boxes):
        return []
    quads = [np.asarray(b, dtype=float) for b in found.boxes]
    strips = [_strip(img, q) for q in quads]
    jobs = [(n, a, b, spaced) for n, s in enumerate(strips) for a, b, spaced in _pieces(s)]
    by_width = sorted(jobs, key=lambda j: j[2] - j[1])
    read: dict[tuple[int, int], list[Char]] = {}
    for i in range(0, len(jobs), 4):
        batch = by_width[i : i + 4]
        padded = max(640, -(-(batch[-1][2] - batch[-1][1]) * 3 // 2 // 32) * 32)  # the model needs empty space after the text
        x = np.zeros((len(batch), 3, HEIGHT, padded), np.float32)
        for row, (n, a, b, _) in enumerate(batch):
            x[row, :, :, : b - a] = (strips[n][:, a:b].transpose(2, 0, 1) / 255 - 0.5) / 0.5
        probs = session.run(None, {session.get_inputs()[0].name: x})[0]
        for (n, a, _, _), p in zip(batch, probs):
            best, score, step = p.argmax(axis=1), p.max(axis=1), padded / len(p)
            q, width = quads[n], strips[n].shape[1]
            out = []
            for t, c in enumerate(best):
                if c == 0 or (t and best[t - 1] == c):
                    continue
                along = min(1.0, (a + (t + 0.5) * step) / width)
                px, py = ((q[0] + q[3]) / 2) * (1 - along) + ((q[1] + q[2]) / 2) * along
                out.append(Char(chars[c], float(score[t]), float(px), float(py)))
            read[n, a] = out
    lines = []
    for n, q in enumerate(quads):
        joined: list[Char] = []
        for m, a, _, spaced in jobs:
            if m == n and (part := read[n, a]):
                if spaced and joined and joined[-1].text != " " and part[0].text != " ":
                    joined.append(Char(" ", 1.0, part[0].x, part[0].y))
                joined += part
        if joined:
            lines.append(Line((q[:, 0].min(), q[:, 1].min(), q[:, 0].max(), q[:, 1].max()), joined))
    return lines
