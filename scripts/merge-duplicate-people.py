#!/usr/bin/env python3
"""Merge duplicate Immich person clusters back into named people after re-clustering.

After lowering facial-recognition maxDistance (or re-clustering with strict settings),
the same person can appear as several separate person clusters. This script uses the
face details from backup-named-people.py plus the current database to find clusters
that mostly contain faces from each old named person, then merges those clusters into
the largest one via the Immich admin API (POST /api/people/merge).

Notes:
- Only merges clusters whose majority of faces belonged to the named person's old
  cluster; mixed/unknown clusters are left untouched.
- If an old named cluster still exists with only a few leftover faces, it is included
  as a source so the merge API carries the name onto the merged target.
- Needs an admin API key for the owner of the named people (usually the admin user),
  plus docker exec access to the PostgreSQL container.
- Always run with --dry-run first.

Example:
  export IMMICH_URL=http://localhost:2283
  export IMMICH_API_KEY=...
  python3 scripts/merge-duplicate-people.py --backup backups/named-people-backup.json --dry-run
  python3 scripts/merge-duplicate-people.py --backup backups/named-people-backup.json
"""
import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path


def psql_json(args, query):
    r = subprocess.run(
        [
            "docker", "exec", "-i", args.postgres_container,
            "psql", "-U", args.db_user, "-d", args.db_name, "-At", "-v", "ON_ERROR_STOP=1",
        ],
        input=query,
        text=True,
        capture_output=True,
    )
    if r.returncode != 0:
        raise RuntimeError("psql failed: " + r.stderr[:1000])
    out = r.stdout.strip()
    return json.loads(out) if out else []


def api_request(method, url, api_key, payload=None, timeout=180):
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
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(errors="replace")[:1000]


def load_backup_named(backup):
    named = backup.get("namedPeople") or []
    if not named:
        raise SystemExit("No namedPeople found in backup")
    by_group = backup.get("faceDetailsByGroup") or {}
    return named, by_group


def build_plan(args, backup):
    named, by_group = load_backup_named(backup)

    cur_rows = psql_json(args, """
      select coalesce(json_agg(t), '[]'::json) from (
        select id, "personGroupId"
        from asset_face
        where "deletedAt" is null and "personGroupId" is not null
      ) t;
    """)
    cur_group = {r["id"]: r["personGroupId"] for r in cur_rows}

    persons = psql_json(args, """
      select coalesce(json_agg(t), '[]'::json) from (
        select "ownerId", "personGroupId", name
        from person
      ) t;
    """)
    info = {(p["ownerId"], p["personGroupId"]): p for p in persons}

    sizes = defaultdict(int)
    for g in cur_group.values():
        sizes[g] += 1

    old_name_by_face = {}
    for old in named:
        old_group = old.get("personGroupId")
        faces = by_group.get(old_group) or old.get("faceDetails") or []
        for f in faces:
            old_name_by_face[f.get("id")] = old.get("name")

    comp = defaultdict(lambda: defaultdict(int))
    for fid, g in cur_group.items():
        n = old_name_by_face.get(fid)
        if n:
            comp[g][n] += 1

    plan = []
    used_groups = set()
    skipped = []
    for old in named:
        name = old.get("name")
        owner = old.get("ownerId")
        old_group = old.get("personGroupId")
        old_faces = by_group.get(old_group) or old.get("faceDetails") or []
        if not name or not owner or not old_group:
            continue
        if (owner, old_group) not in info:
            # Old person row may be gone after a full rebuild; still group by owner.
            pass

        candidates = []
        for g, counts in comp.items():
            c = counts.get(name, 0)
            if c <= 0:
                continue
            total = sizes.get(g, 0)
            if total <= 0 or c <= args.threshold * total:
                continue
            cur_info = info.get((owner, g))
            if cur_info is None:
                # Cluster belongs to another user/owner; skip.
                continue
            cur_name = cur_info.get("name") or ""
            if cur_name and cur_name != name:
                continue
            if (owner, g) in used_groups:
                continue
            candidates.append((c, total, g, cur_name))

        if not candidates:
            skipped.append({"name": name, "reason": "no_majority_cluster"})
            continue

        candidates.sort(reverse=True)
        target = candidates[0][2]
        sources = [x[2] for x in candidates[1:]]

        # Include any still-named cluster for the same person (e.g. tiny leftover
        # from a partial restore) so POST /people/merge transfers the name to target.
        for g, cur_info in info.items():
            g_owner, g_id = g
            if g_owner != owner or g_id == target or g_id in sources:
                continue
            if (g_id in sizes) and (cur_info.get("name") or "") == name:
                sources.append(g_id)

        if not sources:
            # Single cluster already holds the name and all majority faces.
            used_groups.add((owner, target))
            continue

        # Order unnamed/other sources first, named leftovers last.
        sources.sort(key=lambda gid: 1 if (info.get((owner, gid), {}).get("name") or "") == name else 0)
        for gid in [target] + sources:
            used_groups.add((owner, gid))
        plan.append({
            "name": name,
            "ownerId": owner,
            "target": target,
            "targetSize": sizes.get(target, 0),
            "targetName": info.get((owner, target), {}).get("name") or "",
            "sources": sources,
            "oldFaceCount": len(old_faces),
            "coveredOldFaces": sum(x[0] for x in candidates),
        })

    return plan, skipped


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--backup", required=True, help="JSON backup from backup-named-people.py")
    p.add_argument("--url", default=os.environ.get("IMMICH_URL", "http://localhost:2283"))
    p.add_argument("--api-key", default=os.environ.get("IMMICH_API_KEY"))
    p.add_argument("--threshold", type=float, default=0.5,
                   help="Merge a cluster if more than this fraction of its faces belonged to the old named person (default 0.5)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--result", default=None, help="Write merge result JSON here")
    p.add_argument("--postgres-container", default=os.environ.get("IMMICH_POSTGRES_CONTAINER", "immich_postgres"))
    p.add_argument("--db-user", default=os.environ.get("IMMICH_DB_USER", "postgres"))
    p.add_argument("--db-name", default=os.environ.get("IMMICH_DB_NAME", "immich"))
    args = p.parse_args()

    if not (0.0 <= args.threshold < 1.0):
        raise SystemExit("--threshold must be in [0, 1)")

    backup = json.loads(Path(args.backup).read_text())
    plan, skipped = build_plan(args, backup)

    print(f"Planned {len(plan)} merge operation(s) for {args.backup}:")
    for item in plan:
        print(f"  {item['name']}: target={item['target']} ({item['targetName'] or 'unnamed'}, "
              f"{item['targetSize']} faces), merge {len(item['sources'])} cluster(s), "
              f"old faces covered={item['coveredOldFaces']}/{item['oldFaceCount']}")
    if skipped:
        print("Skipped entries:")
        for s in skipped:
            print(f"  {s['name']}: {s['reason']}")

    if args.dry_run:
        print("Dry run: no API changes made.")
        return 0
    if not plan:
        print("Nothing to merge.")
        return 0
    if not args.api_key:
        raise SystemExit("Set IMMICH_API_KEY or pass --api-key")
    base = args.url.rstrip("/")

    st, me = api_request("GET", base + "/api/users/me", args.api_key)
    if st != 200 or not isinstance(me, dict) or not me.get("id"):
        raise SystemExit(f"Unable to identify admin user via /api/users/me: HTTP {st} {me}")
    admin_id = me["id"]

    results = []
    for item in plan:
        if item["ownerId"] != admin_id:
            print(f"SKIP {item['name']}: owned by another user ({item['ownerId']}); "
                  "run as that user or merge manually in the UI")
            results.append({"name": item["name"], "status": "skipped_other_owner"})
            continue
        ids = [item["target"]] + item["sources"]
        st, body = api_request("POST", base + "/api/people/merge", args.api_key, {"ids": ids})
        ok = st == 200 and isinstance(body, list) and all(x.get("success") for x in body)
        if not ok:
            print(f"FAILED {item['name']}: HTTP {st} {body}")
            results.append({"name": item["name"], "status": "failed", "http": st, "body": body})
            continue
        print(f"MERGED {item['name']}: {len(item['sources'])} cluster(s) into {item['target']}")
        results.append({"name": item["name"], "status": "merged", "target": item["target"],
                        "mergedCount": len(item["sources"])})

    if args.result:
        Path(args.result).write_text(json.dumps({"results": results}, indent=2))
        os.chmod(args.result, 0o600)
    failures = [r for r in results if r["status"] == "failed"]
    return 1 if failures else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("FATAL: " + repr(exc), file=sys.stderr)
        sys.exit(1)
