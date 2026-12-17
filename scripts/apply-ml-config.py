#!/usr/bin/env python3
"""Safely apply the tested Immich v3.4.x ML settings via the admin API.

Usage:
  export IMMICH_URL=http://localhost:2283
  export IMMICH_API_KEY=...   # admin API key
  python3 scripts/apply-ml-config.py --dry-run
  python3 scripts/apply-ml-config.py

The script fetches the current full admin config, saves a private backup, updates
only the machineLearning fields below, and PUTs the full config back.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULTS = {
    "clip_model": "ViT-B-16-SigLIP__webli",
    "face_model": "buffalo_l",
    "min_score": 0.7,
    "max_distance": 0.5,
    "min_faces": 3,
    "ocr_model": "PP-OCRv5_mobile",
    "ocr_max_resolution": 736,
    "ocr_min_detection_score": 0.5,
    "ocr_min_recognition_score": 0.8,
    "duplicate_max_distance": 0.01,
}


def request(method, url, api_key, payload=None, timeout=60):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "x-api-key": api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")[:1000]
        raise SystemExit(f"API error {exc.code} for {method} {url}: {body}")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--url", default=os.environ.get("IMMICH_URL", "http://localhost:2283"))
    p.add_argument("--api-key", default=os.environ.get("IMMICH_API_KEY"))
    p.add_argument("--backup-dir", default="backups")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--clip-model", default=DEFAULTS["clip_model"])
    p.add_argument("--face-model", default=DEFAULTS["face_model"])
    p.add_argument("--min-score", type=float, default=DEFAULTS["min_score"])
    p.add_argument("--max-distance", type=float, default=DEFAULTS["max_distance"])
    p.add_argument("--min-faces", type=int, default=DEFAULTS["min_faces"])
    p.add_argument("--ocr-model", default=DEFAULTS["ocr_model"])
    args = p.parse_args()

    if not args.api_key:
        raise SystemExit("Set IMMICH_API_KEY or pass --api-key")
    base = args.url.rstrip("/")

    cfg = request("GET", base + "/api/system-config", args.api_key)
    if not isinstance(cfg, dict) or "machineLearning" not in cfg:
        raise SystemExit("Unexpected /api/system-config response")

    ml = cfg["machineLearning"]
    before = json.dumps(ml, sort_keys=True)

    ml.setdefault("enabled", True)
    clip = ml.setdefault("clip", {})
    clip["enabled"] = True
    clip["modelName"] = args.clip_model

    fr = ml.setdefault("facialRecognition", {})
    fr["enabled"] = True
    fr["modelName"] = args.face_model
    fr["minScore"] = args.min_score
    fr["maxDistance"] = args.max_distance
    fr["minFaces"] = args.min_faces

    ocr = ml.setdefault("ocr", {})
    ocr["enabled"] = True
    ocr["modelName"] = args.ocr_model
    ocr.setdefault("maxResolution", DEFAULTS["ocr_max_resolution"])
    ocr.setdefault("minDetectionScore", DEFAULTS["ocr_min_detection_score"])
    ocr.setdefault("minRecognitionScore", DEFAULTS["ocr_min_recognition_score"])

    dup = ml.setdefault("duplicateDetection", {})
    dup["enabled"] = True
    dup.setdefault("maxDistance", DEFAULTS["duplicate_max_distance"])

    after = json.dumps(ml, sort_keys=True)
    print("Target machineLearning config:")
    print(json.dumps(ml, indent=2))
    if before == after:
        print("No changes needed; config already matches.")
        return 0

    if args.dry_run:
        print("Dry run: not saving or applying.")
        return 0

    bdir = Path(args.backup_dir)
    bdir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(bdir, 0o700)
    except OSError:
        pass
    ts = time.strftime("%Y%m%d-%H%M%S")
    backup = bdir / f"immich-admin-config-{ts}.json"
    backup.write_text(json.dumps(cfg, indent=2))
    os.chmod(backup, 0o600)
    print(f"Saved private backup: {backup}")

    out = request("PUT", base + "/api/system-config", args.api_key, cfg)
    out_ml = out.get("machineLearning", {}) if isinstance(out, dict) else {}
    print("Applied machineLearning config:")
    print(json.dumps(out_ml, indent=2))
    print()
    print("Next steps:")
    print("1. Trigger a full Smart Search re-index (hours on CPU).")
    print("2. For a full facial re-cluster, back up named people BEFORE forcing the job.")
    print("   See docs/runbook.md.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
