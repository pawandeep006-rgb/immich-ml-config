# Immich ML Configuration Guide (v3.4.x)

A pragmatic, sanitized Immich machine-learning configuration and runbook for **CPU-only / Raspberry Pi 5-class hosts**, tested against **Immich v3.4.2**.

This repository contains **examples and operational scripts only**. It does not contain any personal library data, API keys, secrets, or backups.

## What this configuration changes

| Area | Default | This configuration | Why |
|---|---|---|---|
| Smart Search CLIP | `ViT-B-32__openai` (512-dim) | `ViT-B-16-SigLIP__webli` (768-dim) | Better semantic image/text search for objects, scenes and places |
| Facial recognition | `buffalo_l`, `minScore=0.7`, `maxDistance=0.5`, `minFaces=3` | `buffalo_l`, `minScore=0.7`, `maxDistance=0.5`, `minFaces=3` (keep default distance) | Keep the default distance to avoid over-splitting the same person into duplicate clusters; only lower it for look-alikes/twins and expect to merge duplicates afterward |
| OCR | `PP-OCRv5_mobile` enabled | unchanged | Keep text search working |
| Duplicate detection | enabled, `maxDistance=0.01` | unchanged | Keep duplicate detection working |

The full machine-learning field reference is in [`config/machine-learning.example.json`](config/machine-learning.example.json).

## Important limitations

- **No native object detection in Immich v3.4.x.** Immich ML supports CLIP search, facial recognition and OCR. CLIP gives semantic search ("dog on a beach") but does not produce bounding boxes or object labels. For explicit object detection/labels, you need an external workflow/plugin or vision-enrichment sidecar — not this configuration.
- Changing the CLIP model changes the embedding dimension (512 → 768). Immich updates the database dimension automatically, but **Smart Search must be re-indexed over all assets**. On a Pi 5 CPU this can take hours; search results are incomplete until the re-index finishes.
- Changing facial-recognition thresholds and doing a **full forced re-cluster resets existing person clusters**, including names. Back up named people first and restore names after the queue drains — see [`docs/runbook.md`](docs/runbook.md).
- Lowering facial-recognition `maxDistance` below the default `0.5` (for example to `0.45` or `0.40`) increases precision but can split the same person across multiple clusters. After a strict re-cluster, expect to merge duplicates with `scripts/merge-duplicate-people.py` (or the UI), or restore `maxDistance=0.5` and re-cluster again.
- Models are downloaded on demand into the `model-cache` Docker volume. First requests may be slow while models download and load.
- Run Immich **v3.4.3 or newer** when available: v3.4.3 includes an ExifTool security fix. The settings here were tested on v3.4.2.

## Files

| Path | Purpose |
|---|---|
| `docker-compose.example.yml` | Sanitized Immich v3.4.2 compose stack (based on the official release compose) |
| `.env.example` | Environment variable template |
| `config/machine-learning.example.json` | Machine-learning settings reference (not a full admin config payload) |
| `scripts/apply-ml-config.py` | Safely fetch, back up and update Immich admin ML settings via API |
| `scripts/backup-named-people.py` | Export named people and face mappings before a facial re-cluster |
| `scripts/restore-named-people.py` | Re-map and restore names/metadata after a facial re-cluster |
| `scripts/merge-duplicate-people.py` | Merge split/duplicate person clusters back into named people via the admin API using the backup face mapping |
| `docs/runbook.md` | Step-by-step setup, re-index/re-cluster, verification and rollback |

## Quick start

1. Copy the environment template and edit paths/password:

```bash
cp .env.example .env
```

Set `UPLOAD_LOCATION`, `DB_DATA_LOCATION` and a strong alphanumeric `DB_PASSWORD` in `.env`.

2. Copy the compose example:

```bash
cp docker-compose.example.yml docker-compose.yml
docker compose up -d
```

3. Apply the ML settings through the Immich UI (**Administration → Settings → Machine Learning**) or with the helper script:

```bash
export IMMICH_URL=http://localhost:2283
export IMMICH_API_KEY=your-admin-api-key
python3 scripts/apply-ml-config.py --dry-run
python3 scripts/apply-ml-config.py
```

Create an admin API key in Immich and keep it out of git.

4. Trigger a full Smart Search re-index (Administration → Jobs → Smart Search → all), or via API:

```bash
curl -X PUT "$IMMICH_URL/api/jobs/smartSearch" \
  -H "x-api-key: $IMMICH_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"command":"start","force":true}'
```

5. For a full facial-recognition rebuild, follow [`docs/runbook.md`](docs/runbook.md). **Back up named people first.** If a strict threshold splits the same person into multiple clusters, run `scripts/merge-duplicate-people.py` (see the runbook) or merge them in the UI.

## Backup and privacy

Never commit:

- `.env`, API keys, tokens, passwords
- `backups/` (admin config dumps, person/face backups, logs)
- database dumps or media
- personal names, face IDs, IP addresses or library statistics

`backups/`, `.env` and logs are listed in `.gitignore`.

## Disclaimer

This is an unofficial community configuration guide. Immich changes frequently; verify model names and admin options against your installed Immich version before applying. Test in a non-production environment first, keep backups, and review all scripts before running them.
