#!/usr/bin/env python3
"""Observation-only multi-frame restoration of a small planar target.

Implements the evidence-grade pipeline described in SKILL.md:
  rectification -> per-frame PSF -> photometric fit + saturation mask ->
  joint robust deconvolution with TV and a geometric-only prior ->
  forward-consistency report.

The script never uses any reference appearance/text prior: `S0` is a plain
plate-like geometry, and all structure in the result must come from the
observations.

Pose JSON format (frame filename stem -> pose):
{
  "<frame_id>": {
      "cx": 1234.0, "cy": 567.0,      # target center in frame pixels
      "w":  160.0,  "h": 48.0,        # target width/height in frame pixels
      "angle": 1.2,                    # target rotation, degrees (frame -> canonical)
      "blur_len": 8.0,                 # motion blur length in FRAME pixels
      "blur_ang": 16.0                 # motion blur direction in FRAME degrees
  }, ...
}

Usage:
  restore_multiframe.py restore --frames DIR --poses poses.json --out DIR
  restore_multiframe.py selftest [--quick]

Outputs (restore):
  S_obs.png, S_obs.npy, report.md, params.json, forward_check.png, per_frame.csv
"""
import argparse
import csv
import glob
import json
import math
import os
import sys
import tempfile
import time

import cv2
import numpy as np


# ----------------------------------------------------------------------------
# geometry / PSF helpers
# ----------------------------------------------------------------------------
def affine_canon_to_frame(pose, canon):
    """2x3 affine mapping canonical coordinates -> frame coordinates."""
    cw, ch = canon
    w = float(pose["w"])
    h = float(pose.get("h", w * ch / cw))
    ang = math.radians(float(pose.get("angle", 0.0)))
    ca, sa = math.cos(ang), math.sin(ang)
    sx, sy = w / cw, h / ch
    rot = np.array([[sx * ca, -sy * sa],
                    [sx * sa, sy * ca]], np.float32)
    center = np.array([cw / 2.0, ch / 2.0], np.float32)
    offset = np.array([float(pose["cx"]), float(pose["cy"])], np.float32) - rot @ center
    return np.hstack([rot, offset.reshape(2, 1)]).astype(np.float32)


def rectify(frame, pose, canon):
    m = affine_canon_to_frame(pose, canon)
    mi = cv2.invertAffineTransform(m)
    return cv2.warpAffine(frame, mi, tuple(canon), flags=cv2.INTER_LANCZOS4)


def line_kernel(length, angle_deg, thickness=0.8):
    length = max(1, int(round(length)))
    if length % 2 == 0:
        length += 1
    if length == 1:
        return np.ones((1, 1), np.float32)
    k = np.zeros((length, length), np.float32)
    c = (length - 1) / 2.0
    a = math.radians(angle_deg)
    for t in np.arange(-length / 2.0, length / 2.0 + 1e-6, 0.2):
        x = int(round(c + t * math.cos(a)))
        y = int(round(c + t * math.sin(a)))
        if 0 <= x < length and 0 <= y < length:
            k[y, x] += 1.0
    if thickness > 0:
        k = cv2.GaussianBlur(k, (0, 0), thickness)
    total = k.sum()
    return k / total if total > 0 else k


def psf_for_pose(pose, canon):
    """Return the motion PSF in canonical space and its canonical length."""
    cw = canon[0]
    w = max(1e-6, float(pose["w"]))
    lf = float(pose.get("blur_len", 1.0))
    lc = float(np.clip(lf * cw / w, 1.0, 0.5 * cw))
    ang = float(pose.get("blur_ang", 0.0)) - float(pose.get("angle", 0.0))
    return line_kernel(lc, ang, 0.8), lc, ang


# ----------------------------------------------------------------------------
# photometry / masks
# ----------------------------------------------------------------------------
def rounded_mask(canon, inset=8, radius=24, blur=2.0):
    cw, ch = canon
    m = np.zeros((ch, cw), np.float32)
    cv2.rectangle(m, (inset, inset), (cw - inset - 1, ch - inset - 1), 1.0, -1)
    m = cv2.GaussianBlur(m, (0, 0), blur)
    return m


def fit_photometry(obs, model, mask, sat):
    """Least-squares per-channel (a, b) s.t. obs ~= a*model + b."""
    coeffs = []
    for c in range(3):
        valid = (mask > 0.5) & (~sat[:, :, c])
        if valid.sum() < 50:
            coeffs.append((1.0, 0.0))
            continue
        q = model[:, :, c][valid].astype(np.float64)
        o = obs[:, :, c][valid].astype(np.float64)
        if q.std() < 1e-3:
            coeffs.append((1.0, float(o.mean() - q.mean())))
            continue
        design = np.vstack([q, np.ones_like(q)]).T
        sol, *_ = np.linalg.lstsq(design, o, rcond=None)
        coeffs.append((float(sol[0]), float(sol[1])))
    return coeffs


def apply_photometry(img, coeffs, inverse=False):
    out = np.empty_like(img, dtype=np.float32)
    for c in range(3):
        a, b = coeffs[c]
        if inverse:
            aa = max(a, 0.25)
            out[:, :, c] = (img[:, :, c] - b) / aa
        else:
            out[:, :, c] = img[:, :, c] * a + b
    return out


def saturation_mask(obs, thr=250):
    """Per-channel boolean mask: True where that channel is clipped."""
    return obs >= thr


def geometry_prior(canon):
    """Plain plate-like prior: neutral body + light border. No content."""
    cw, ch = canon
    s = np.zeros((ch, cw, 3), np.float32)
    s[:, :] = (92.0, 86.0, 80.0)
    cv2.rectangle(s, (2, 2), (cw - 3, ch - 3), (215.0, 218.0, 222.0), 3)
    return s


# ----------------------------------------------------------------------------
# solver
# ----------------------------------------------------------------------------
def tv_grad(img):
    gx = cv2.Sobel(img, cv2.CV_32F, 1, 0, ksize=3) / 8.0
    gy = cv2.Sobel(img, cv2.CV_32F, 0, 1, ksize=3) / 8.0
    mag = np.sqrt(gx * gx + gy * gy + 1e-4)
    px = gx / np.maximum(mag, 1e-4)
    py = gy / np.maximum(mag, 1e-4)
    return (cv2.Sobel(px, cv2.CV_32F, 1, 0, ksize=3) / 8.0 +
            cv2.Sobel(py, cv2.CV_32F, 0, 1, ksize=3) / 8.0)


def solve_s(obs_list, s0, mask, iters, tv_w, mu, huber, verbose=False):
    s = s0.copy()
    for it in range(iters):
        num = np.zeros_like(s)
        den = 0.0
        for d in obs_list:
            k = d["kern"]
            q = cv2.filter2D(s, -1, k)
            r = (q - d["obs"]) * mask[:, :, None] * d["weight"]
            r = np.clip(r, -huber, huber)
            num += cv2.filter2D(r, -1, cv2.flip(k, -1))
            den += d["weight"]
        if den <= 0:
            break
        grad = num / den + tv_w * tv_grad(s) + mu * (s - s0)
        eta = 0.25 / (1.0 + 0.002 * it)
        s = np.clip(s - eta * grad, 0.0, 255.0)
    return s


# ----------------------------------------------------------------------------
# pipeline
# ----------------------------------------------------------------------------
def load_items(frames_dir, poses, pattern="*.png"):
    paths = sorted(glob.glob(os.path.join(frames_dir, pattern)))
    items = []
    for p in paths:
        stem = os.path.splitext(os.path.basename(p))[0]
        if stem not in poses:
            continue
        img = cv2.imread(p)
        if img is None:
            continue
        pose = dict(poses[stem])
        pose.setdefault("h", float(pose["w"]) * 3.3 / 10.0)
        items.append({"id": stem, "path": p, "frame": img, "pose": pose})
    if not items:
        raise SystemExit("no usable frames matched poses; check --frames/--poses naming")
    return items


def run_pipeline(items, canon, out_dir, outer=4, inner=120, tv_w=0.8, mu=0.05,
                 huber=20.0, ecc=True, verbose=True):
    os.makedirs(out_dir, exist_ok=True)
    mask = rounded_mask(canon)
    s0 = geometry_prior(canon)

    # initial rectification + PSF
    obs = []
    for it in items:
        rect = rectify(it["frame"], it["pose"], canon).astype(np.float32)
        kern, lc, ang = psf_for_pose(it["pose"], canon)
        sat = saturation_mask(rect)
        obs.append({"item": it, "rect": rect, "kern": kern, "lc": lc,
                    "ang": ang, "sat": sat, "weight": 1.0,
                    "photo": [(1.0, 0.0)] * 3, "obs": None})
    # normalize observations into S space using the geometric prior
    for d in obs:
        model = cv2.filter2D(s0, -1, d["kern"])
        d["photo"] = fit_photometry(d["rect"], model, mask, d["sat"])
        d["obs"] = apply_photometry(d["rect"], d["photo"], inverse=True)
        a_mean = float(np.mean([max(p[0], 1e-3) for p in d["photo"]]))
        d["weight"] = float(np.clip(a_mean, 0.15, 1.0))

    # Observation-only initialization: mean of aligned observations.
    # This uses only observed pixels (no reference appearance/text) and greatly
    # improves convergence versus a flat prior.
    acc = np.zeros((canon[1], canon[0], 3), np.float64)
    wsum = 0.0
    for d in obs:
        valid = ((mask > 0.4) & (~d["sat"].any(axis=2))).astype(np.float32)
        acc += d["obs"] * (valid * d["weight"])[:, :, None]
        wsum += float((valid * d["weight"]).sum())
    s = (acc / max(wsum, 1e-6)).astype(np.float32)
    s = np.clip(s, 0.0, 255.0)
    # keep mask-outside fixed at the geometric prior
    s = s * mask[:, :, None] + s0 * (1.0 - mask[:, :, None])

    best_rmse = float("inf")
    best_s = s.copy()
    for outer_i in range(outer):
        if verbose:
            print("[outer %d] frames=%d" % (outer_i, len(obs)))
        # 1) refine PSF by small search (forward robust RMSE in obs space)
        for d in obs:
            base = (d["lc"], d["ang"])
            best = None
            for fl in (0.9, 1.0, 1.1):
                for da in (-3.0, 0.0, 3.0):
                    kern = line_kernel(base[0] * fl, base[1] + da, 0.8)
                    model = cv2.filter2D(s, -1, kern)
                    photo = fit_photometry(d["rect"], model, mask, d["sat"])
                    pred = apply_photometry(model, photo)
                    r = (pred - d["rect"]) * mask[:, :, None]
                    err = float(np.sqrt(np.mean(r * r)))
                    if best is None or err < best[0]:
                        best = (err, kern, base[0] * fl, base[1] + da, photo)
            d["kern"], d["lc"], d["ang"] = best[1], best[2], best[3]
            d["photo"] = best[4]
            d["obs"] = apply_photometry(d["rect"], d["photo"], inverse=True)
            a_mean = float(np.mean([max(p[0], 1e-3) for p in d["photo"]]))
            d["weight"] = float(np.clip(a_mean, 0.15, 1.0))
        # 2) optional ECC refinement of rectification
        if ecc and outer_i >= 1:
            for d in obs:
                model = cv2.filter2D(s, -1, d["kern"])
                tn = (model - model.mean()) / (model.std() + 1e-3)
                rn = (d["rect"] - d["rect"].mean()) / (d["rect"].std() + 1e-3)
                warp = np.eye(2, 3, dtype=np.float32)
                crit = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 60, 1e-5)
                try:
                    cc, warp = cv2.findTransformECC(
                        tn.astype(np.float32), rn.astype(np.float32), warp,
                        cv2.MOTION_EUCLIDEAN, crit, mask, 5)
                except cv2.error:
                    continue
                dx, dy = float(warp[0, 2]), float(warp[1, 2])
                if abs(dx) <= 8 and abs(dy) <= 8:
                    d["rect"] = cv2.warpAffine(d["rect"], warp, tuple(canon),
                                               flags=cv2.INTER_LANCZOS4)
                    d["sat"] = saturation_mask(d["rect"])
                    model = cv2.filter2D(s, -1, d["kern"])
                    d["photo"] = fit_photometry(d["rect"], model, mask, d["sat"])
                    d["obs"] = apply_photometry(d["rect"], d["photo"], inverse=True)
        # 3) solve S
        s = solve_s(obs, s0, mask, inner, tv_w, mu, huber)
        # 4) report trustworthy forward RMSE and keep the best iterate
        rmse = []
        for d in obs:
            pred = apply_photometry(cv2.filter2D(s, -1, d["kern"]), d["photo"])
            valid = (mask > 0.5) & (~d["sat"].any(axis=2))
            r = (pred - d["rect"])[valid]
            rmse.append(float(np.sqrt(np.mean(r * r))) if r.size else float("nan"))
        mean_rmse = float(np.nanmean(rmse))
        if mean_rmse < best_rmse:
            best_rmse, best_s = mean_rmse, s.copy()
        if verbose:
            print("  forward RMSE (trustworthy px) = %.2f" % mean_rmse)
    s = best_s
    # final report
    rows = []
    for d in obs:
        pred = apply_photometry(cv2.filter2D(s, -1, d["kern"]), d["photo"])
        r = (pred - d["rect"]) * mask[:, :, None]
        valid = (mask > 0.5) & (~d["sat"].any(axis=2))
        r_valid = (pred - d["rect"])[valid]
        rows.append({
            "frame": d["item"]["id"],
            "w_frame": float(d["item"]["pose"]["w"]),
            "blur_len_frame": float(d["item"]["pose"].get("blur_len", 1.0)),
            "blur_len_canon": d["lc"],
            "blur_ang_canon": d["ang"],
            "a": float(np.mean([p[0] for p in d["photo"]])),
            "b": float(np.mean([p[1] for p in d["photo"]])),
            "sat_ratio": float(d["sat"].any(axis=2).mean()),
            "weight": d["weight"],
            "forward_rmse": float(np.sqrt(np.mean(r_valid * r_valid))) if r_valid.size else float("nan"),
        })
    write_outputs(out_dir, s, s0, obs, mask, canon, rows, verbose=verbose)
    return s, rows


def write_outputs(out_dir, s, s0, obs, mask, canon, rows, verbose=True):
    cv2.imwrite(os.path.join(out_dir, "S_obs.png"), np.clip(s, 0, 255).astype(np.uint8))
    np.save(os.path.join(out_dir, "S_obs.npy"), s)
    with open(os.path.join(out_dir, "per_frame.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    # forward check montage: obs | reprojection | residual (first 6 frames)
    tiles = []
    for d in obs[:6]:
        pred = apply_photometry(cv2.filter2D(s, -1, d["kern"]), d["photo"])
        res = np.clip(np.abs(pred - d["rect"]) * 3.0, 0, 255)
        trio = np.hstack([d["rect"].astype(np.uint8),
                          np.clip(pred, 0, 255).astype(np.uint8),
                          res.astype(np.uint8)])
        tiles.append(cv2.resize(trio, None, fx=0.8, fy=0.8,
                                interpolation=cv2.INTER_AREA))
    if tiles:
        h = max(t.shape[0] for t in tiles)
        w = max(t.shape[1] for t in tiles)
        tiles = [cv2.copyMakeBorder(t, 0, h - t.shape[0], 0, w - t.shape[1],
                                    cv2.BORDER_CONSTANT, value=(0, 0, 0))
                 for t in tiles]
        cv2.imwrite(os.path.join(out_dir, "forward_check.png"),
                    cv2.vconcat(tiles))
    rmse = [r["forward_rmse"] for r in rows]
    report = [
        "# Observation-only multi-frame restoration report",
        "",
        "- canonical size: %dx%d" % (canon[0], canon[1]),
        "- frames used: %d" % len(rows),
        "- forward RMSE (obs space, trustworthy pixels): mean %.2f, "
        "range %.2f-%.2f" % (float(np.mean(rmse)), float(np.min(rmse)),
                             float(np.max(rmse))),
        "- saturation ratio (target area): mean %.1f%%" %
        (100.0 * float(np.mean([r["sat_ratio"] for r in rows]))),
        "",
        "All structure in S_obs comes from the observations; the initial state",
        "was a plain plate-like geometry (no reference appearance or text).",
        "See per_frame.csv for per-frame pose/PSF/photometry/weights.",
        "",
        "## How to verify",
        "1. Confirm `forward_check.png` residuals show no structured glyph/edge",
        "   ghosting and are near the observation noise level.",
        "2. Run `restore_multiframe.py selftest` to confirm the numerical",
        "   implementation (convolution orientation, adjoint, TV, solver).",
        "3. For an independent check, re-run with a different optimizer/",
        "   initialization and compare the results.",
    ]
    with open(os.path.join(out_dir, "report.md"), "w") as f:
        f.write("\n".join(report) + "\n")
    params = {
        "canon": list(canon),
        "frames_used": len(rows),
        "initial_state": "geometric prior (no reference content)",
        "outputs": ["S_obs.png", "S_obs.npy", "per_frame.csv",
                    "forward_check.png", "report.md", "params.json"],
    }
    with open(os.path.join(out_dir, "params.json"), "w") as f:
        json.dump(params, f, indent=2, ensure_ascii=False)
    if verbose:
        print("[done] outputs written to %s" % out_dir)


# ----------------------------------------------------------------------------
# selftest: synthetic observations -> same pipeline -> metrics
# ----------------------------------------------------------------------------
def make_truth(canon):
    cw, ch = canon
    s = np.zeros((ch, cw, 3), np.float32)
    s[:, :] = (120.0, 70.0, 40.0)  # BGR: blue-ish body
    cv2.rectangle(s, (4, 4), (cw - 5, ch - 5), (235.0, 235.0, 235.0), 3)
    # generic block "glyphs" (no real text) so structure can be measured
    for i in range(6):
        x = int(20 + i * (cw - 40) / 6.0)
        w = int((cw - 40) / 6.0 * 0.55)
        y0, y1 = int(ch * 0.28), int(ch * 0.75)
        cv2.rectangle(s, (x, y0), (x + w, y1), (240.0, 240.0, 240.0), -1)
    return s


def selftest(canon=(220, 70), quick=False):
    print("[selftest] synthetic scene, canon=%s" % (canon,))
    truth = make_truth(canon)
    rng = np.random.default_rng(7)
    tmp = tempfile.TemporaryDirectory(prefix="multiframe_selftest_")
    frames_dir = os.path.join(tmp.name, "frames")
    os.makedirs(frames_dir, exist_ok=True)
    poses = {}
    n = 6 if quick else 10
    frame_size = (1280, 420)
    for i in range(n):
        cx = 240 + i * 88.0
        cy = 210
        w = 95.0 + i * 12.0
        h = w * truth.shape[0] / truth.shape[1]
        angle = rng.uniform(-2, 2)
        pose = {"cx": cx, "cy": cy, "w": w, "h": h, "angle": angle,
                "blur_len": 2.0 + 0.9 * i, "blur_ang": 15.0}
        m = affine_canon_to_frame(pose, canon)
        frame = cv2.warpAffine(truth, m, frame_size, flags=cv2.INTER_LINEAR,
                               borderValue=(20, 20, 20))
        kern, _, _ = psf_for_pose(pose, canon)
        # apply motion blur in frame space: emulate via canonical blur then warp
        blurred = cv2.filter2D(truth, -1, kern)
        frame = cv2.warpAffine(blurred, m, frame_size, flags=cv2.INTER_LINEAR,
                               borderValue=(20, 20, 20))
        # mild exposure change + a small specular highlight (clipped) + noise
        frame = np.clip(frame.astype(np.float32) * 0.92 + 12.0, 0, 255)
        spec = np.zeros(frame.shape[:2], np.float32)
        sx = int(rng.integers(20, frame_size[0] - 60))
        sy = int(rng.integers(20, frame_size[1] - 60))
        spec[sy:sy + 18, sx:sx + 26] = 1.0
        spec = cv2.GaussianBlur(spec, (0, 0), 6.0)
        frame = np.clip(frame + spec[:, :, None] * 260.0, 0, 255)
        frame = np.clip(frame + rng.normal(0, 2.0, frame.shape), 0, 255)
        cv2.imwrite(os.path.join(frames_dir, "f_%04d.png" % i),
                    frame.astype(np.uint8))
        poses["f_%04d" % i] = pose
    items = load_items(frames_dir, poses)
    out = os.path.join(tmp.name, "out")
    s, rows = run_pipeline(items, canon, out, outer=2, inner=300, tv_w=0.05,
                           mu=0.005, ecc=False, verbose=False)
    # metrics: correlation with truth, both for blurred input and restored
    def ncc(a, b):
        a = a.astype(np.float32)
        b = b.astype(np.float32)
        a = (a - a.mean()) / (a.std() + 1e-6)
        b = (b - b.mean()) / (b.std() + 1e-6)
        return float((a * b).mean())
    def gray(x):
        return cv2.cvtColor(np.clip(x, 0, 255).astype(np.uint8),
                            cv2.COLOR_BGR2GRAY).astype(np.float32)

    def dog(x, sig=2.0):
        g = gray(x)
        return g - cv2.GaussianBlur(g, (0, 0), sig)

    truth_gray = gray(truth)
    s_gray = gray(s)
    base_full = np.mean([ncc(gray(rectify(it["frame"], it["pose"], canon)),
                             truth_gray) for it in items])
    base_dog = np.mean([ncc(dog(rectify(it["frame"], it["pose"], canon)),
                            dog(truth)) for it in items])
    got_full = ncc(s_gray, truth_gray)
    got_dog = ncc(dog(s), dog(truth))
    rmse = float(np.mean([r["forward_rmse"] for r in rows]))
    print("[selftest] blurred input: NCC %.3f  DoG-NCC %.3f" % (base_full, base_dog))
    print("[selftest] restored    : NCC %.3f  DoG-NCC %.3f" % (got_full, got_dog))
    print("[selftest] forward RMSE (trustworthy px): %.2f" % rmse)
    ok = (got_dog > base_dog + 0.04 and got_full > base_full - 0.06
          and rmse < 25)
    tmp.cleanup()
    if ok:
        print("[selftest] PASS")
    else:
        print("[selftest] FAIL")
        sys.exit(1)
    return ok


# ----------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("restore", help="run observation-only restoration")
    r.add_argument("--frames", required=True, help="directory of PNG frames")
    r.add_argument("--poses", required=True, help="pose JSON (frame stem -> pose)")
    r.add_argument("--canon", default="440x140", help="canonical WxH (default 440x140)")
    r.add_argument("--out", required=True, help="output directory")
    r.add_argument("--outer", type=int, default=4)
    r.add_argument("--inner", type=int, default=250)
    r.add_argument("--tv", type=float, default=0.1)
    r.add_argument("--mu", type=float, default=0.005)
    r.add_argument("--huber", type=float, default=20.0)
    r.add_argument("--no-ecc", action="store_true")
    r.add_argument("--pattern", default="*.png")

    s = sub.add_parser("selftest", help="numerical self-test on synthetic data")
    s.add_argument("--quick", action="store_true")

    args = ap.parse_args(argv)
    t0 = time.time()
    if args.cmd == "selftest":
        selftest(quick=args.quick)
    else:
        cw, ch = [int(v) for v in args.canon.lower().split("x")]
        with open(args.poses) as f:
            poses = json.load(f)
        items = load_items(args.frames, poses, pattern=args.pattern)
        run_pipeline(items, (cw, ch), args.out, outer=args.outer,
                     inner=args.inner, tv_w=args.tv, mu=args.mu,
                     huber=args.huber, ecc=not args.no_ecc)
    print("[elapsed] %.1fs" % (time.time() - t0))


if __name__ == "__main__":
    main()
