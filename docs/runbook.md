# Runbook: Immich ML configuration, re-index and facial re-cluster

Tested against **Immich v3.4.2** (CPU-only, Raspberry Pi 5 8 GB). Commands assume the default container names from `docker-compose.example.yml`: `immich_server`, `immich_postgres`, `immich_redis`, `immich_machine_learning`.

## 1. Before you start

1. Keep a recent Immich database backup (Administration → Backup, or your own `pg_dump`).
2. Export named people and their face mappings:
   ```bash
   python3 scripts/backup-named-people.py --output backups/named-people-backup.json
   ```
3. Store backups outside git. The script creates mode `600` files; `backups/` is ignored by `.gitignore`.
4. Create an admin API key in Immich for API commands. Keep it in an environment variable, never in the repository.

## 2. Apply machine-learning settings

Use the Immich UI (**Administration → Settings → Machine Learning**) or the helper script:

```bash
export IMMICH_URL=http://localhost:2283
export IMMICH_API_KEY=...
python3 scripts/apply-ml-config.py --dry-run
python3 scripts/apply-ml-config.py
```

The script saves a full pre-change admin config backup under `backups/` and updates only the ML fields.

Settings applied:

- Smart Search CLIP: `ViT-B-16-SigLIP__webli`
- Facial recognition: `buffalo_l`, `minScore=0.7`, `maxDistance=0.5`, `minFaces=3`
- OCR: `PP-OCRv5_mobile` enabled (defaults)
- Duplicate detection: enabled, `maxDistance=0.01`

> Keep `maxDistance` at the default `0.5` unless you are specifically separating look-alikes or twins. A lower value (e.g. `0.45` or `0.40`) increases precision but can split the same person into several clusters; expect to merge duplicates or revert to `0.5`.

## 3. Smart Search full re-index

Changing the CLIP model changes the embedding dimension from 512 to 768. Immich logs the dimension update and requires a full re-index.

UI: **Administration → Jobs → Smart Search → run ALL / forced**.

API:

```bash
curl -X PUT "$IMMICH_URL/api/jobs/smartSearch" \
  -H "x-api-key: $IMMICH_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"command":"start","force":true}'
```

Check queue progress:

```bash
curl -s "$IMMICH_URL/api/queues/smartSearch" -H "x-api-key: $IMMICH_API_KEY"
```

On CPU-only hardware this can take hours. Search results are incomplete until the queue drains. Keep an eye on CPU temperature/load on small hosts.

## 4. Facial recognition re-cluster with name preservation

### When you need this

- You changed facial-recognition settings and want existing clusters rebuilt from scratch.
- Different people are being grouped under the same person or a person page shows wrong faces.

A normal "missing faces" run only processes unassigned faces. A **forced** run resets all machine-learning face assignments and deletes/recreates person clusters; **named people can be deleted** during this process.

### Step 4a: Back up named people (mandatory)

```bash
python3 scripts/backup-named-people.py --output backups/named-people-backup.json
```

### Step 4b: Trigger a full forced facial-recognition run

First check whether the job is already running:

```bash
curl -s "$IMMICH_URL/api/queues/facialRecognition" -H "x-api-key: $IMMICH_API_KEY"
```

If a job is already running, pause and empty the waiting queue (the active item must finish first):

```bash
curl -X PUT "$IMMICH_URL/api/jobs/facialRecognition" \
  -H "x-api-key: $IMMICH_API_KEY" -H "Content-Type: application/json" \
  -d '{"command":"pause"}'
curl -X PUT "$IMMICH_URL/api/jobs/facialRecognition" \
  -H "x-api-key: $IMMICH_API_KEY" -H "Content-Type: application/json" \
  -d '{"command":"empty"}'
```

Wait until the queue reports `active: 0` and `waiting: 0`, then start the forced run and resume the queue:

```bash
curl -X PUT "$IMMICH_URL/api/jobs/facialRecognition" \
  -H "x-api-key: $IMMICH_API_KEY" -H "Content-Type: application/json" \
  -d '{"command":"start","force":true}'
curl -X PUT "$IMMICH_URL/api/jobs/facialRecognition" \
  -H "x-api-key: $IMMICH_API_KEY" -H "Content-Type: application/json" \
  -d '{"command":"resume"}'
```

Or use the UI equivalent: **Administration → Jobs → Facial Recognition → ALL / forced**.

### Step 4c: Immediately start the restore watcher in the background

Start this right after triggering the forced job:

```bash
nohup python3 scripts/restore-named-people.py \
  --backup backups/named-people-backup.json \
  --wait \
  > restore.log 2>&1 &
```

The watcher waits until the `facialRecognition` queue is idle for about two minutes, then maps old named people to new clusters by face-ID overlap and restores name/birthDate/favorite/hidden/color. It errors out if the queue never becomes busy within 10 minutes. The restore logic checks the current face overlap even if an old named cluster survived the re-cluster; if an old cluster holds only a few stray faces, the name is moved to the cluster containing the majority of the old faces and the stale duplicate name is cleared. Check progress with:

```bash
tail -f restore.log
```

While the re-cluster runs:

- Avoid renaming or merging people in the UI until the queue finishes and the restore watcher completes.
- People/clusters will be rebuilt progressively; expect missing names temporarily.
- On a Pi 5 CPU with tens of thousands of faces, expect many hours.

## 5. Verify

```bash
curl -s "$IMMICH_URL/api/queues/facialRecognition" -H "x-api-key: $IMMICH_API_KEY"
curl -s "$IMMICH_URL/api/queues/smartSearch" -H "x-api-key: $IMMICH_API_KEY"
```

- Named people should be restored (check `restore.log` and the result JSON).
- Check Explore → People for clusters and names.
- Try text searches for objects/scenes, places and named people.
- If the same person is split across multiple clusters after a strict threshold, merge them back with the merge helper (requires an admin API key and docker exec access to PostgreSQL):
  ```bash
  export IMMICH_URL=http://localhost:2283
  export IMMICH_API_KEY=...
  python3 scripts/merge-duplicate-people.py --backup backups/named-people-backup.json --dry-run
  python3 scripts/merge-duplicate-people.py --backup backups/named-people-backup.json
  ```
  The script uses the old named-face mapping to find clusters whose majority of faces belonged to each named person and calls `POST /api/people/merge` to merge them into the largest cluster, carrying the name over. Review the dry-run output first; you can also merge people manually in **Explore → People** by selecting the duplicate entries and clicking **Merge**.
- If different people are still grouped under one name, you can lower `maxDistance` slightly (e.g. `0.45`) and re-cluster, but expect more duplicate clusters to merge afterward. Raising it back to the default `0.5` reduces over-splitting. Stay within the recommended `0.3`–`0.7` range.

## 6. Rollback

- **ML settings**: re-apply a saved admin config JSON from `backups/` via the API/UI (or restore the specific fields).
- **Smart Search**: any CLIP model change that changes the embedding dimension requires a full Smart Search re-index; reverting the config alone is not enough.
- **People/faces**: restoring the old database backup is the safest full rollback if the cluster rebuild was not acceptable. The backup-named-people script only restores names/metadata, not the old cluster grouping. API person merges cannot be undone automatically; take a database backup or snapshot the `person`/`asset_face` mappings before running merges.

## 7. Notes and limitations

- **Object detection**: Immich v3.4.x has no native object-detection ML task. CLIP provides semantic search; bounding boxes/object labels require an external workflow/plugin or vision sidecar.
- **Security**: prefer the latest Immich patch release (v3.4.3+ includes an ExifTool security fix). Keep Immich and its database backups protected; do not expose port 2283 to untrusted networks without a reverse proxy/firewall.
- **Database backups**: ensure regular backups are configured before re-indexing/re-clustering.
