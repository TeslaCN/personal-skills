#!/usr/bin/env python3
"""OCR gate for readability verification (not a content proof).

Runs OCR (RapidOCR if installed, else the tesseract CLI) on an image, optionally
compares the result with an expected string, and prints a JSON result.

Usage:
  ocr_gate.py --image crop.png [--expected TEXT] [--upscale 2]
              [--min-conf 0.5] [--min-match 0.5]

Exit code: 0 if OCR produced text and (if expected) the character match ratio
meets --min-match; 1 otherwise.
"""
import argparse
import difflib
import json
import os
import shutil
import subprocess
import sys
import tempfile

import cv2


def run_rapidocr(img):
    from rapidocr_onnxruntime import RapidOCR  # optional dependency
    engine = RapidOCR()
    result, _ = engine(img)
    if not result:
        return "", 0.0
    text = "".join(str(item[1]) for item in result)
    conf = min(float(item[2]) for item in result)
    return text, conf


def run_tesseract(img):
    exe = shutil.which("tesseract")
    if not exe:
        raise RuntimeError("neither rapidocr_onnxruntime nor tesseract is available")
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        tmp = f.name
    try:
        cv2.imwrite(tmp, img)
        out = subprocess.run([exe, tmp, "stdout", "--psm", "7"],
                             capture_output=True, text=True)
        if out.returncode != 0:
            return "", 0.0
        text = "".join(out.stdout.split())
        return text, 0.0  # tesseract CLI does not expose confidence here
    finally:
        os.unlink(tmp)


def match_ratio(got, expected):
    if not expected:
        return None
    return difflib.SequenceMatcher(None, got, expected).ratio()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--image", required=True)
    ap.add_argument("--expected", default=None)
    ap.add_argument("--upscale", type=float, default=2.0)
    ap.add_argument("--min-conf", type=float, default=0.5)
    ap.add_argument("--min-match", type=float, default=0.5)
    args = ap.parse_args(argv)

    img = cv2.imread(args.image)
    if img is None:
        raise SystemExit("cannot read image: %s" % args.image)
    if args.upscale and args.upscale != 1.0:
        img = cv2.resize(img, None, fx=args.upscale, fy=args.upscale,
                         interpolation=cv2.INTER_LANCZOS4)

    engine = "rapidocr"
    try:
        text, conf = run_rapidocr(img)
    except Exception:
        engine = "tesseract"
        text, conf = run_tesseract(img)

    ratio = match_ratio(text, args.expected)
    ok = bool(text) and conf >= args.min_conf
    if ratio is not None:
        ok = ok and ratio >= args.min_match
    result = {
        "image": args.image,
        "engine": engine,
        "text": text,
        "confidence": round(conf, 4),
        "expected": args.expected,
        "match_ratio": None if ratio is None else round(ratio, 4),
        "pass": ok,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
