#!/usr/bin/env python3
"""Back up Immich named people and their face IDs before a facial re-cluster.

Uses docker exec psql; no Immich API key needed. Output is written with mode 600
and should never be committed. Run from a host that can run docker exec.

Example:
  python3 scripts/backup-named-people.py
  python3 scripts/backup-named-people.py --output backups/named-people.json
"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path


def psql_json(container, user, db, query):
    r = subprocess.run(
        [
            "docker", "exec", "-i", container,
            "psql", "-U", user, "-d", db, "-At", "-v", "ON_ERROR_STOP=1",
        ],
        input=query,
        text=True,
        capture_output=True,
    )
    if r.returncode != 0:
        raise SystemExit("psql failed: " + r.stderr[:1000])
    out = r.stdout.strip()
    return json.loads(out) if out else []


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", default=None)
    p.add_argument("--postgres-container", default=os.environ.get("IMMICH_POSTGRES_CONTAINER", "immich_postgres"))
    p.add_argument("--db-user", default=os.environ.get("IMMICH_DB_USER", "postgres"))
    p.add_argument("--db-name", default=os.environ.get("IMMICH_DB_NAME", "immich"))
    args = p.parse_args()

    ts = time.strftime("%Y%m%d-%H%M%S")
    out = Path(args.output or f"backups/named-people-backup-{ts}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(out.parent, 0o700)
    except OSError:
        pass

    q_named = """
    select coalesce(json_agg(t), '[]'::json) from (
      select p."ownerId", p."personGroupId", p.name, p."birthDate",
             p."isHidden", p."isFavorite", p.color, p."faceAssetId", p."updatedAt"
      from person p
      where p.name <> ''
    ) t;
    """
    named = psql_json(args.postgres_container, args.db_user, args.db_name, q_named) or []

    q_faces = """
    select coalesce(json_agg(t), '[]'::json) from (
      select af.id, af."personGroupId", af."sourceType", af."isVisible", af."assetId"
      from asset_face af
      where af."deletedAt" is null
        and af."personGroupId" in (select "personGroupId" from person where name <> '')
    ) t;
    """
    face_meta = psql_json(args.postgres_container, args.db_user, args.db_name, q_faces) or []
    by_group = {}
    for f in face_meta:
        by_group.setdefault(f["personGroupId"], []).append(f)
    for person in named:
        person["faceDetails"] = by_group.get(person["personGroupId"], [])

    backup = {
        "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "namedPeople": named,
        "faceDetailsByGroup": by_group,
    }
    out.write_text(json.dumps(backup, indent=2))
    os.chmod(out, 0o600)
    print(f"Backed up {len(named)} named people and {len(face_meta)} face records to {out}")
    print("Keep this file private; it contains personal names and face IDs.")


if __name__ == "__main__":
    sys.exit(main())
