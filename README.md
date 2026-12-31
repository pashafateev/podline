# podline Automation

Local automation project for the podline production workflow.

Environment note
- This scaffold currently targets Python 3.9+ so it runs on the machine as-is.

Current scope
- The working manual-assisted path is implemented end to end through Podbean draft creation, with a Podline-owned S3 bucket as the authoritative store for all new session media.
- Core inspection commands: `pod init`, `pod health`, `pod list`, `pod status`, `pod cache-clear`.
- Ingest commands: `pod ct-list`, `pod ct-ingest` (Cozytrack) and `pod import <folder>` (Riverside/local). `pod scan` and `pod refresh` are retired — they registered drive-path sessions the S3 pipeline cannot process.
- Auphonic commands: `pod auphonic-prepare`, `pod auphonic-preview`, `pod auphonic-offset`, `pod auphonic-start`, `pod auphonic-reset`, `pod auphonic-inspect`, `pod auphonic-sync`. Productions read audio directly from S3 through the Auphonic external service — there are no local uploads. `auphonic-reset` abandons a prepared/previewed production and requeues the session for a fresh prepare (e.g. after a role reconciliation).
- Editing and post-edit commands: `pod workspace` (optional `--stems` repair workspace), `pod finalize`, `pod transcript-refresh`, `pod episode-meta`, `pod podbean-draft`.
- The external drive is no longer required for the pipeline; it remains readable history for pre-S3 sessions. File-touching commands on those old sessions fail with a clear "no artifacts registered" error.
- `recorded_at` is best-effort metadata. The recorder date is not always reliable, so this value may reflect filesystem timing rather than a true recording timestamp.
- Silent extra spoken tracks are ignored during classification, so sessions with empty `Tr3`/`Tr4` files can still classify correctly as 2-speaker sessions.
- Add `--debug` to CLI commands when you want verbose request-level logging in `logs/automation.log`.

Project layout
- `src/podline/`: application code
- `tests/`: unit tests
- `scripts/`: one-off operational scripts (e.g. the Auphonic remote-input pilot)
- `state/`: SQLite DB and health file
- `logs/`: local logs
- `staging/`: temporary working area for future pipeline phases
- `cache/`: checksum-keyed local copies of S3 artifacts (safe to clear with `pod cache-clear`)

S3 media storage
- A private Podline S3 bucket is the authoritative store for session media; `src/podline/storage.py` and `src/podline/artifacts.py` hold the storage layer (content-addressed keys `sessions/{session_uid}/{kind}/{sha256}/{filename}`, checksum-verified downloads, replace-in-place `media_artifacts` rows).
- Configure it under `storage.*` in `config.local.yaml` (`enabled`, `bucket`, `region`, optional `key_prefix`, optional `profile` for a dedicated AWS credentials profile). Setting `enabled: false` pauses new ingests without affecting anything else.
- Transient S3 upload failures retry automatically as complete transfers with bounded multipart concurrency and exponential backoff. Podline verifies content-addressed size and checksum after ambiguous failures, so final failures remain safe to rerun.
- Auphonic reads S3 audio through an Amazon S3 external service registered in the Auphonic account (read-only IAM user); set its UUID as `auphonic.s3_service_id`. `scripts/setup_iam_users.sh` provisions the IAM users.
- `pod health` reports storage access and cache usage; `pod cache-clear` empties the local cache (entries re-download on demand). Workspaces under `~/podline/workspaces/` are never touched by cache clearing; retire them with `pod workspace-clean` once episodes are out (dry run by default, `--apply` deletes workspaces of `draft_created` sessions untouched for 14+ days, `--older-than-days` to tune).

Getting started

Install the `pod` command with [uv](https://docs.astral.sh/uv/), then run it from any folder. Podline is not published to a package registry yet, so install it from a checkout:
```bash
uv tool install /path/to/podline
uv tool update-shell   # only if your shell cannot find `pod` afterwards
pod init
pod health
```
The first `pod init` asks whether you already have Podline data. Enter its folder (for example, an old checkout) to keep using the sessions and settings there, or press Enter to start fresh. To choose or change the folder later, run `pod init --use /path/to/folder`.

After pulling changes, update with `uv tool install --force --reinstall /path/to/podline`. Audio commands also need `ffmpeg` (`brew install ffmpeg`).

For development, use an editable environment:
```bash
cd /path/to/podline
uv sync --extra dev
uv run --extra dev python -m pytest
```

Config
- No config file is needed to start. By default, data lives in `~/podline` and Auphonic, Podbean and S3 storage are off until you configure them.
- Without `--config`, Podline uses the first of these that exists: `~/.config/podline/config.yaml`, the folder chosen in `pod init`, `~/podline/config.yaml`. It never reads a config from the current folder; `pod init` only offers to use that folder if it holds sessions.
- `--config /path/to/config.yaml` selects another config, and `--config personal` selects `~/podline-personal/config.yaml`. If that file is missing, the command stops without using the default account.
- Each config is merged with the `config.local.yaml` beside it. Settings you leave out use the defaults.
- `runtime_home` sets where data lives. A config chosen with `--config` that does not set it keeps its data in its own folder, so separate accounts never share a database. Paths may start with `~`; relative paths are read from the config's folder.
- If the folder chosen in `pod init` goes missing, commands stop instead of starting with an empty database.
- Keep committed defaults in `config.yaml`.
- Put machine-specific paths and secrets in `config.local.yaml`, which is gitignored.
- Start from `config.local.yaml.example` and copy it to `config.local.yaml`.
- The recording root is `02_recordings/`, with session folders directly under it.
- `auphonic.preset_ids.transcript_refresh` should point at a single-track preset that produces WebVTT subtitles from the edited final master. You can also pass this per run with `pod transcript-refresh --preset <id-or-name>`.
- Cozytrack ingest config lives under `cozytrack.*`:
  - `base_url` — Cozytrack API base URL (default `http://localhost:3000`).
  - `api_key` — value sent as `X-API-Key` to Cozytrack endpoints; required.
  - `download_subdir` — subfolder under `raw_root` where Cozytrack ingests land (default `cozytrack`).
  - `request_timeout_seconds` — HTTP request/download timeout (default `600`).

Planned next steps
- combine the post-edit steps into a smoother single command once the pieces stay stable
- add cleanup/retention rules for staging and generated artifacts
- improve release verification after Podbean draft creation
- evaluate whether external-service inputs are worth formalizing into the workflow; see `docs/open-issues.md`

Quick path
```bash
pod ct-list                  # find the recording
pod next <cozytrack-id>      # ingest it, then prepare, apply offsets, render, build the Cubase workspace
pod next @1 --master ep52    # after editing: finalize, title/description, Podbean draft
pod status @1                # shows the next step and the command for it at any time
```

- `pod next` runs every automatic step until you are needed, then stops and prints what to do. Re-running it resumes from the session's saved state and never repeats a completed step.
- Add `--preview` to stop at the Auphonic edit page before any paid processing; run `pod next @1` (without the flag) to render. A run with an explicit `--preview` never starts rendering or any later step: on an already previewed session it re-opens the edit page, past the render stage it is refused, and it cannot be combined with `--master`. Offsets are applied once, before the preview, so changes you make on the edit page are kept. Set `workflow.preview_before_render: true` to preview by default; that default stops once, so the next plain `pod next @1` renders. Use `--no-preview` to skip it for one run.
- `--master` is accepted only while the session is waiting for the edited mix. `--master ep52` looks for `<paths.cubase_projects_root>/ep52/Mixdown/ep52.<ext>` when that optional key is set, then the session workspace and `04_deliverables/masters/`.
- When a step fails, `pod next` stops, prints the error and the manual command for the session's current state. It adds no recovery of its own; an interrupted render still needs `pod auphonic-sync --session <uid>`.
- Given a Cozytrack session id instead of a tracked session, `pod next` ingests it first with the `pod ct-ingest` defaults. If ingest needs a decision (for example more than four active tracks), it stops and points at `pod ct-ingest <id> --list-tracks`. An already tracked recording is resumed by `@1`, its session uid, or its Cozytrack id; once it has an Auphonic production it is never re-ingested.
- `pod next` does not refresh the transcript from the final master, because that costs as many Auphonic credits as a full render. The title, description, and draft use the current transcript, normally the pre-edit one, so its text and timings can differ from the edited audio. To refresh it anyway, run `pod finalize @1 --master ep52` and `pod transcript-refresh @1`, then `pod next @1`.
- The flow ends at an unpublished Podbean draft. Every command in the manual workflow below keeps working.

Current workflow (manual steps)
1. Ingest the session

For Cozytrack (remote stems):
```bash
pod ct-list                    # show ready Cozytrack sessions, excludes already-ingested
pod ct-ingest <id> --list-tracks  # inspect role, participant, duration, start, and source id
pod ct-ingest <cozytrack-id>   # download, classify, upload tracks to S3, register
pod list
```

For Riverside (local files):
```bash
pod import <folder>            # classify, upload tracks to S3, register
pod list
```

Notes on ingest:
- Tracks are hashed and uploaded to `s3://<bucket>/sessions/<uid>/raw_track/...`; packet-derived durations are stored for the offset step. Nothing is written to the external drive.
- Cozytrack roles come from stable participant ids (`host-local-ch-N` → hostN, guests numbered by recorder start order), and files are named in recorder order — not row-creation order, which can interleave a guest between host channels. Sessions without participant ids keep the legacy creation-order naming.
- If reconnects leave more than four active source tracks, inspect them with `pod ct-ingest <id> --list-tracks`, then explicitly omit known-irrelevant clips with repeated selectors such as `--exclude guest4 --exclude guest5`. A selector may be the displayed role or exact Cozytrack track id. Podline never discards a track automatically based on its duration, and exclusions do not delete the Cozytrack source files.
- Re-running `pod ct-ingest` on an already-ingested session reconciles its stored roles against Cozytrack participant ids (the migration path for sessions ingested before identity-based roles). If roles change on a session that already has a prepared production, run `pod auphonic-reset` and re-run `pod auphonic-prepare`/`auphonic-offset` so the preset wiring picks up the corrected roles.
- When `pod ct-ingest` dedups onto a session that was first registered via `pod import`, the surviving session gains the Cozytrack source ids (tracks paired by content hash) before roles are reconciled — without them, multitrack offset topology cannot resolve. The ids are persisted in the same transaction as the association, and a session left half-migrated by an interrupted or pre-migration run is detected on the next `pod ct-ingest`, which re-downloads and heals it in place by content hash — recovery never depends on fingerprints or file naming, and content that matches nothing is reported rather than guessed at.
- Cozytrack downloads land in a disposable staging folder that is removed after registration; re-running `pod ct-ingest <id>` is a no-op, and re-importing an identical folder is detected by content fingerprint.
- WebM/Opus stems are passed through to Auphonic as-is via the S3 service reference.

2. Prepare the Auphonic production without starting it
```bash
pod auphonic-prepare @1 --debug   # creates the production and attaches S3 tracks
pod auphonic-offset @1            # dry run; uses durations stored at ingest
pod auphonic-offset @1 --apply    # offset every track shorter than the reference
pod auphonic-preview @1
pod auphonic-inspect --session @1
```

Run `pod auphonic-offset` before preview/start. Durations come from audio packet timing recorded at ingest. Cozytrack starts each track's recorder sequentially and stops them all together, so a track's start offset equals its duration shortfall against the reference (the longest track). Every shorter track is offset — remote tracks and additional host-local channels alike; for sessions with more than 2 tracks and unequal durations, stable participant identity validates that all registered tracks belong to a topology containing both host-local and remote channels. The longest validated track is the reference even when a remote recorder started first. For those sessions, duration-derived offsets must also agree with Cozytrack recorder creation times within 0.5 seconds, preventing a delayed stop from being mistaken for an early start. Two-track sessions remain duration-derived even when Cozytrack topology is available. Tracks already equal to the reference are reported as aligned and skipped. When all spoken tracks have exactly equal durations, including local recorder imports, no Cozytrack metadata is required and no offsets are updated (also with `--apply`). The command updates the prepared production and does not start processing.

When a track's length disagrees with its Cozytrack start time, the error names the track, how much time it lost or gained, and the rate (ms/min and ppm). A steady loss usually means that browser's audio clock drifted; Safari has been seen running about 520 ppm slow, about 2.4 s over 77 minutes. The same numbers can also come from a late start or a missing chunk, so correction is never automatic:

```bash
pod auphonic-offset @1 --correct-drift Tr3.webm          # preview: render + listening clips, uploads nothing
pod auphonic-offset @1 --correct-drift Tr3.webm --apply  # upload, re-point the Auphonic track, set offsets
```

The preview resamples the track so it runs from its Cozytrack start to the common stop. It saves the result and before/after clips to `~/podline/workspaces/<session_uid>/drift-check/<track>/`. The clips are taken from moments where the guests trade turns, with the drifting track on the right, the reference in the centre and the other tracks on the left. Listen before applying: each `before` clip should drift and each `after` clip should stay in sync. If an `after` clip is still off, the loss was not steady; fix it by hand instead. `--apply` stores the stretched file as a separate `raw_track_corrected` artifact; the raw track stays unchanged. Every later step (prepare, offsets, stems) then uses the corrected file for that role. The correction refuses the reference track, tracks within tolerance, anything over 2,000 ppm, and a track that started before the reference unless another track agrees with the reference's timing (otherwise the reference itself may have gained time). If several tracks drift, repeat `--correct-drift` for each one. Applying refuses to change anything until every drifting track is included. Corrected tracks are recorded in Podline only after Auphonic accepts them, so a failed `--apply` can simply be re-run.

3. Start Auphonic after previewing the edit page
```bash
pod auphonic-start @1 --debug
pod status @1
```

The pre-edit master and transcript are persisted to S3 and a workspace is created automatically at `~/podline/workspaces/<session_uid>/` with both files. `pod workspace @1` recreates or refreshes it at any time.

Optional repair branch after reviewing the Auphonic master

Normal episodes continue directly to the master edit. If an episode needs microphone-level repair, enable **Individual Tracks / FLAC** on the existing Auphonic production, reprocess it, then run:

```bash
pod auphonic-sync --session @1
pod workspace @1 --stems
```

The second command keeps the session in `waiting_for_finalize` and creates:

```text
~/podline/workspaces/<session_uid>/
├── <pre-edit-master>.mp3
├── <transcript>.vtt
├── stems/
│   ├── Jonathan.flac
│   └── Pasha.flac
└── repair-manifest.json
```

The stem ZIP is optional. When present, Podline safely validates it, maps every FLAC to the exact prepared Auphonic track and persisted speaker role, and stores one immutable `pre_edit_stem` artifact per role without replacing any `raw_track`. Missing, extra, duplicate, non-FLAC, symlink, absolute-path, and path-traversal entries are rejected before extraction.

`repair-manifest.json` records the role, workspace and source checksums, Auphonic production and track IDs, configured offset, any offset Podline applied, the shared target duration, and the loudness status. If the exported durations show that Auphonic already rendered the offsets, Podline copies the stems unchanged; otherwise it applies the production offsets while constructing the workspace. Re-running `pod workspace @1 --stems` refreshes Podline-managed master, transcript, stem, and manifest files but preserves Cubase projects, exported masters, and other user-created files.

> Auphonic individual tracks are processed but are **not loudness-normalized**. Run a final loudness and true-peak check on the repaired Cubase mix before `pod finalize`.

After repairing and mixing the stems in Cubase, rejoin the normal flow:

```bash
pod finalize @1 --master <export>
pod episode-meta @1
pod podbean-draft @1
```

4. Edit in Cubase from the workspace, export the final master, then attach it
```bash
pod finalize @1 --master ep16
```

Notes:
- `--master ep16` resolves against the session workspace first, then `04_deliverables/masters/` when the drive is mounted. Full paths and bare filenames also work.
- Finalize uploads the edited master to S3 as the session's `final_master` artifact.

5. Optional: refresh the transcript from the edited final master
```bash
pod transcript-refresh @1
```

Notes:
- This costs as many Auphonic credits as a full render, so `pod next` skips it. Without it, later steps use the pre-edit transcript.
- This creates a single-track Auphonic production reading the final master from S3, downloads the new WebVTT file, and stores it as the session's current transcript artifact (the previous object stays in the bucket as history).
- If polling or downloading is interrupted after Auphonic starts, re-running the command resumes the stored refresh production instead of creating a duplicate.
- A successful refresh invalidates previously generated episode metadata, so run `pod episode-meta @1` again before creating the Podbean draft.

6. Generate episode metadata with the OpenAI API
```bash
export OPENAI_API_KEY=...
pod episode-meta @1
pod status @1
```

`pod episode-meta` remains a manual step. It sends the current registered VTT
transcript to the Responses API and saves the structured title and description.
Before generation, it reads recent published titles from the configured RSS feed
and supplies them as style-only references; the transcript remains the only factual
source for the current episode. Each run refreshes
`cache/published-title-history.json` under the runtime directory after a successful
feed read. A failed read preserves and uses the last published-title snapshot;
without a saved snapshot, generation uses only the transcript.
The model defaults to `gpt-5.6` with low reasoning effort and a 120-second
timeout. The RSS request defaults to a five-second timeout and the 20 most recent
titles; override those values in the optional `episode_metadata` config section.
Feed requests ask for uncompressed responses and reject compressed replies.
Reads have a one-megabyte response cap and a total deadline that includes DNS
resolution, redirects, and body reads. A timed-out download is terminated. Titles
longer than 200 characters are ignored so external data cannot grow the prompt
without bound.
The API key is read only from `OPENAI_API_KEY`, never from YAML.

7. Create the Podbean draft
```bash
pod podbean-draft @1
pod status @1
```

Cleanup status
- Source media and generated artifacts are authoritative in S3; the local cache under `~/podline/cache/` is a replaceable copy (`pod cache-clear`).
- Workspaces under `~/podline/workspaces/` persist through editing and release, then get retired with `pod workspace-clean --apply` after the retention window (default 14 days untouched, `draft_created` sessions only). Everything except a Cubase project saved in the workspace re-materializes from S3.
- Auphonic staging files under `~/podline/staging/` are transient; a retention policy is still a follow-up item.
