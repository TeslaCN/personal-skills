#!/usr/bin/env python3
"""Build a hash manifest for an evidence pack.

Classifies files as original / derived / illustrative, records SHA-256 and
size, and optionally writes a Markdown summary. The manifest is the baseline
for "what is original vs what was processed".

Usage:
  evidence_manifest.py --root <pack dir> [--out manifest.json]
                       [--original 01_original/*.mp4] [--md summary.md]

Role rules:
  - matched by --original (glob or path, relative to --root or absolute): original
  - path contains a top-level name starting with "06" / containing "illustrative": illustrative
  - everything else: derived
"""
import argparse
import datetime
import fnmatch
import glob
import hashlib
import json
import os
import platform
import sys

SKIP_DIRS = {".git", ".svn", "__pycache__"}
TOOL_NAME = "evidence_manifest.py"
TOOL_VERSION = "1.0.0"


def sha256(path, chunk=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def role_for(rel, originals):
    rel_posix = rel.replace(os.sep, "/")
    for pat in originals:
        pat = pat.replace(os.sep, "/")
        if fnmatch.fnmatch(rel_posix, pat) or fnmatch.fnmatch(os.path.basename(rel_posix), pat):
            return "original"
        if rel_posix == pat or rel_posix.startswith(pat.rstrip("/") + "/"):
            return "original"
    top = rel_posix.split("/")[0].lower()
    if top.startswith("06") or "illustrative" in top or "synthetic" in top:
        return "illustrative"
    return "derived"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", required=True, help="evidence pack directory")
    ap.add_argument("--out", default=None, help="manifest path (default: <root>/manifest.json)")
    ap.add_argument("--original", action="append", default=[],
                    help="glob/path of original files (relative to root or absolute); repeatable")
    ap.add_argument("--md", default=None, help="optional Markdown summary path")
    ap.add_argument("--note", action="append", default=[], help="free-form notes; repeatable")
    args = ap.parse_args(argv)

    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        raise SystemExit("not a directory: %s" % root)
    out_path = os.path.abspath(args.out) if args.out else os.path.join(root, "manifest.json")

    items = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            path = os.path.join(dirpath, name)
            if os.path.abspath(path) == out_path:
                continue
            rel = os.path.relpath(path, root)
            try:
                role = role_for(rel, args.original)
                items.append({
                    "path": rel.replace(os.sep, "/"),
                    "role": role,
                    "bytes": os.path.getsize(path),
                    "sha256": sha256(path),
                })
            except OSError as exc:
                print("skip %s: %s" % (rel, exc), file=sys.stderr)

    counts = {}
    for it in items:
        counts[it["role"]] = counts.get(it["role"], 0) + 1
    manifest = {
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "tool": {"name": TOOL_NAME, "version": TOOL_VERSION},
        "environment": {
            "platform": platform.platform(),
            "python": platform.python_version(),
        },
        "root": ".",
        "summary": {
            "files": len(items),
            "by_role": counts,
            "total_bytes": sum(it["bytes"] for it in items),
        },
        "notes": args.note,
        "items": items,
    }
    with open(out_path, "w") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
    print("wrote %s (%d files, roles=%s)" % (out_path, len(items), counts))

    if args.md:
        lines = [
            "# Evidence manifest",
            "",
            "Generated: %s" % manifest["generated_at"],
            "",
            "| path | role | bytes | sha256 (first 16) |",
            "|---|---|---|---|",
        ]
        for it in items:
            lines.append("| %s | %s | %d | %s… |" %
                         (it["path"], it["role"], it["bytes"], it["sha256"][:16]))
        if args.note:
            lines += ["", "## Notes", ""] + ["- %s" % n for n in args.note]
        with open(args.md, "w") as f:
            f.write("\n".join(lines) + "\n")
        print("wrote %s" % args.md)


if __name__ == "__main__":
    main()
