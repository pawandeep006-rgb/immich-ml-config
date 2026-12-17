#!/usr/bin/env python3
"""Restore named people after an Immich forced facial-recognition re-cluster.

Maps each old named person to a new person group by face-ID overlap and restores
name, birthDate, isHidden, isFavorite and color. Optionally waits for the
facialRecognition Bull queue to drain before restoring.

Example:
  python3 scripts/restore-named-people.py --backup backups/named-people-backup.json --wait --dry-run
  nohup python3 scripts/restore-named-people.py --backup backups/named-people-backup.json --wait \
    > restore.log 2>&1 &
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def log(msg):
    print(f"{datetime.now().astimezone().isoformat()} {msg}", flush=True)


def docker(*args, input_text=None):
    return subprocess.run(["docker", *args], input=input_text, text=True, capture_output=True)


def redis_int(container, cmd, key):
    r = docker("exec", container, "valkey-cli", "--raw", cmd, key)
    try:
        return int(r.stdout.strip())
    except Exception:
        return -1


def queue_counts(redis_container, key_prefix, queue):
    base = f"{key_prefix}:{queue}"
    wait = redis_int(redis_container, "LLEN", f"{base}:wait")
    active = redis_int(redis_container, "LLEN", f"{base}:active")
    delayed = redis_int(redis_container, "ZCARD", f"{base}:delayed")
    paused = redis_int(redis_container, "LLEN", f"{base}:paused")
    return wait, active, delayed, paused


def wait_for_queue_idle(args):
    seen_busy = False
    idle_streak = 0
    last_log = 0.0
    started_at = time.time()
    log("Waiting for facial-recognition queue to drain...")
    while True:
        wait, active, delayed, paused = queue_counts(args.redis_container, args.redis_key_prefix, args.queue)
        busy = (wait + active + delayed) > 0
        if busy:
            seen_busy = True
            idle_streak = 0
            if time.time() - last_log > 60:
                log(f"queue busy: wait={wait} active={active} delayed={delayed} paused={paused}")
                last_log = time.time()
        else:
            idle_streak += 1
            log(f"queue idle check {idle_streak}/{args.idle_checks} (paused={paused})")
            if idle_streak >= args.idle_checks and seen_busy:
                return
            if not seen_busy and (time.time() - started_at) > args.start_timeout:
                raise RuntimeError(
                    "facialRecognition queue never became busy within "
                    f"{args.start_timeout}s; trigger the forced job first (or omit --wait)"
                )
        time.sleep(args.poll_seconds)


def psql_json(args, query):
    r = docker(
        "exec", "-i", args.postgres_container,
        "psql", "-U", args.db_user, "-d", args.db_name, "-At", "-v", "ON_ERROR_STOP=1",
        input_text=query,
    )
    if r.returncode != 0:
        raise RuntimeError("psql failed: " + r.stderr[:1000])
    out = r.stdout.strip()
    return json.loads(out) if out else []


def psql_exec(args, sql):
    r = docker(
        "exec", "-i", args.postgres_container,
        "psql", "-U", args.db_user, "-d", args.db_name, "-v", "ON_ERROR_STOP=1",
        input_text=sql,
    )
    if r.returncode != 0:
        raise RuntimeError("psql exec failed: " + r.stderr[:1500])
    return r.stdout


def sql_str(s):
    if s is None:
        return "NULL"
    return "'" + str(s).replace("'", "''") + "'"


def sql_bool(v):
    return "true" if v else "false"


def sql_date(v):
    if not v:
        return "NULL"
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(v)):
        raise ValueError("bad date: " + str(v))
    return "'" + str(v) + "'"


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--backup", required=True, help="JSON backup from backup-named-people.py")
    p.add_argument("--wait", action="store_true", help="Wait for facialRecognition queue to drain first")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--result", default=None, help="Write restore result JSON here")
    p.add_argument("--postgres-container", default=os.environ.get("IMMICH_POSTGRES_CONTAINER", "immich_postgres"))
    p.add_argument("--db-user", default=os.environ.get("IMMICH_DB_USER", "postgres"))
    p.add_argument("--db-name", default=os.environ.get("IMMICH_DB_NAME", "immich"))
    p.add_argument("--redis-container", default=os.environ.get("IMMICH_REDIS_CONTAINER", "immich_redis"))
    p.add_argument("--redis-key-prefix", default=os.environ.get("IMMICH_REDIS_KEY_PREFIX", "immich_bull"))
    p.add_argument("--queue", default="facialRecognition")
    p.add_argument("--poll-seconds", type=int, default=30)
    p.add_argument("--idle-checks", type=int, default=4)
    p.add_argument("--start-timeout", type=int, default=600, help="Seconds to wait for the forced job to start")
    args = p.parse_args()

    backup = json.loads(Path(args.backup).read_text())
    named = backup.get("namedPeople") or []
    if not named:
        raise SystemExit("No namedPeople found in backup")
    log(f"Loaded {len(named)} named people from backup")

    if args.wait:
        wait_for_queue_idle(args)

    counts = psql_json(args, """
      select json_agg(t) from (
        select
          (select count(*) from asset_face where "deletedAt" is null and "personGroupId" is not null) as assigned,
          (select count(*) from asset_face where "deletedAt" is null and "personGroupId" is null) as unassigned,
          (select count(*) from person) as persons,
          (select count(*) from person where name <> '') as named
      ) t;
    """)[0]
    log("current counts: " + json.dumps(counts))
    if counts["assigned"] < 1 or counts["persons"] < 1:
        raise SystemExit("No assigned faces/persons found; refusing to restore names")

    persons = psql_json(args, """
      select coalesce(json_agg(t), '[]'::json) from (
        select "ownerId", "personGroupId", name, "birthDate", "isHidden", "isFavorite", color
        from person
      ) t;
    """)
    cur_rows = psql_json(args, """
      select coalesce(json_agg(t), '[]'::json) from (
        select id, "personGroupId"
        from asset_face
        where "deletedAt" is null and "personGroupId" is not null
      ) t;
    """)
    cur_group = {r["id"]: r["personGroupId"] for r in cur_rows}
    person_by_key = {(p["ownerId"], p["personGroupId"]): p for p in persons}
    name_by_key = {(p["ownerId"], p["personGroupId"]): (p["name"] or "") for p in persons}

    items = []
    for old in named:
        owner = old.get("ownerId")
        old_group = old.get("personGroupId")
        if not owner or not old_group or not UUID_RE.match(owner) or not UUID_RE.match(old_group):
            raise ValueError("Bad ownerId/personGroupId in backup for " + str(old.get("name")))
        faces = old.get("faceDetails") or []
        counts_map = {}
        for f in faces:
            ng = cur_group.get(f.get("id"))
            if ng:
                counts_map[ng] = counts_map.get(ng, 0) + 1
        candidates = sorted(
            [
                {"personGroupId": g, "overlap": c}
                for g, c in counts_map.items()
                if (owner, g) in person_by_key
            ],
            key=lambda x: -x["overlap"],
        )
        # Do not assume an old named cluster is intact just because its row and
        # name survived the re-cluster. It may be a leftover with only a few
        # faces while the real cluster is unnamed elsewhere. Only preserve it
        # when it still holds at least half of the old faces.
        old_overlap = counts_map.get(old_group, 0)
        preserved = (
            (owner, old_group) in name_by_key
            and name_by_key[(owner, old_group)] == old.get("name")
            and (len(faces) == 0 or old_overlap * 2 >= len(faces))
        )
        items.append({
            "old": old,
            "preserved": preserved,
            "candidates": [] if preserved else candidates,
            "faceCount": len(faces),
        })

    results = []
    claimed = {}
    for it in items:
        if it["preserved"]:
            results.append({"name": it["old"]["name"], "status": "already_present", "personGroupId": it["old"]["personGroupId"]})
            claimed[(it["old"]["ownerId"], it["old"]["personGroupId"])] = it["old"]["name"]

    pending = [it for it in items if not it["preserved"]]
    pending.sort(key=lambda it: (it["candidates"][0]["overlap"] if it["candidates"] else 0), reverse=True)

    updates = []
    stale_clears = []
    for it in pending:
        old = it["old"]
        owner = old["ownerId"]
        chosen = None
        for c in it["candidates"]:
            key = (owner, c["personGroupId"])
            cur_name = name_by_key.get(key)
            if cur_name is None:
                continue
            if cur_name and cur_name != old["name"]:
                continue
            claim = claimed.get(key)
            if claim and claim != old["name"]:
                continue
            chosen = c
            break
        if not chosen:
            results.append({"name": old["name"], "status": "unmapped", "candidates": it["candidates"][:5]})
            log(f"UNMAPPED {old['name']}: candidates={it['candidates'][:5]}")
            continue
        old_group = old["personGroupId"]
        if old_group != chosen["personGroupId"] and name_by_key.get((owner, old_group)) == old["name"]:
            stale_clears.append({"ownerId": owner, "personGroupId": old_group, "oldName": old["name"]})
            log(f"CLEAR stale duplicate name {old['name']} on old cluster {old_group}")
        key = (owner, chosen["personGroupId"])
        claimed[key] = old["name"]
        updates.append({
            "oldName": old["name"],
            "ownerId": owner,
            "personGroupId": chosen["personGroupId"],
            "overlap": chosen["overlap"],
            "faceCount": it["faceCount"],
            "birthDate": old.get("birthDate"),
            "isHidden": old.get("isHidden"),
            "isFavorite": old.get("isFavorite"),
            "color": old.get("color"),
        })
        log(f"MAP {old['name']} -> {chosen['personGroupId']} overlap={chosen['overlap']}/{it['faceCount']}")
        results.append({
            "name": old["name"],
            "status": "restored" if not args.dry_run else "would_restore",
            "personGroupId": chosen["personGroupId"],
            "overlap": chosen["overlap"],
            "faceCount": it["faceCount"],
        })

    if updates and not args.dry_run:
        lines = ["BEGIN;"]
        for u in updates:
            lines.append(
                'UPDATE person SET name = {name}, "birthDate" = {bd}, "isHidden" = {hid}, '
                '"isFavorite" = {fav}, color = {col}, "updateId" = immich_uuid_v7() '
                'WHERE "ownerId" = {owner} AND "personGroupId" = {guid};'.format(
                    name=sql_str(u["oldName"]),
                    bd=sql_date(u["birthDate"]),
                    hid=sql_bool(u["isHidden"]),
                    fav=sql_bool(u["isFavorite"]),
                    col=sql_str(u["color"]),
                    owner=sql_str(u["ownerId"]),
                    guid=sql_str(u["personGroupId"]),
                )
            )
        for c in stale_clears:
            lines.append(
                'UPDATE person SET name = \'\', "updateId" = immich_uuid_v7() '
                'WHERE "ownerId" = {owner} AND "personGroupId" = {guid} AND name = {oldname};'.format(
                    owner=sql_str(c["ownerId"]),
                    guid=sql_str(c["personGroupId"]),
                    oldname=sql_str(c["oldName"]),
                )
            )
        lines.append("COMMIT;")
        psql_exec(args, "\n".join(lines))
        log(f"Applied {len(updates)} person updates and cleared {len(stale_clears)} stale duplicate names")
    elif updates and args.dry_run:
        log("Dry run: no SQL updates applied")

    final_counts = psql_json(args, """
      select json_agg(t) from (
        select
          (select count(*) from person where name <> '') as named,
          coalesce((select json_agg(name order by name) from person where name <> ''), '[]'::json) as names
      ) t;
    """)[0]
    log("final counts: " + json.dumps(final_counts))
    result_path = args.result or (str(Path(args.backup).with_suffix("")) + "-restore-result.json")
    if not args.dry_run:
        Path(result_path).write_text(json.dumps({
            "completedAt": datetime.now().astimezone().isoformat(),
            "counts": counts,
            "finalCounts": final_counts,
            "results": results,
        }, indent=2))
        os.chmod(result_path, 0o600)
        log("Wrote result: " + result_path)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        log("FATAL: " + repr(exc))
        sys.exit(1)
