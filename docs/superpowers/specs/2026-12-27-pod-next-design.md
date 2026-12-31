# `pod next`: reach each production checkpoint in one command

Date: 2026-12-27. Refs #10, #57. Supersedes the closed PR #58 (`pod continue`).

## Intent

A normal episode takes about ten CLI commands today. The operator should get
from one point where they are needed to the next with a single command, without
remembering the order of the steps in between.

## Checkpoints

`pod next <session>` runs every automatic step until the operator is needed,
then stops and prints what to do.

| Run | What it does | Stops at |
|---|---|---|
| `pod next @1` | prepare the Auphonic production, apply offsets, start the render, wait, build the workspace | Cubase workspace path |
| `pod next @1 --preview` | prepare, apply offsets, open the Auphonic edit page | preview, before any paid processing |
| `pod next @1` (after a preview stop) | start the render, wait, build the workspace | Cubase workspace path |
| `pod next @1 --master ep52` | finalize, generate title and description, create the Podbean draft | unpublished draft, with its review link |

Rules:

- The preview stop is opt-in per run with `--preview`. A config key
  `workflow.preview_before_render` (default `false`) makes it the default; then
  `--no-preview` skips it for one run. *(My call: you said preview is a good
  option, not a required stop.)*
- A session already at the preview stop continues on the next run without the
  flag; the configured default only applies until the stop is reached once. An
  explicit `--preview` always stops at the edit page and never starts paid
  processing; past the render stage, or together with `--master`, it is
  refused and nothing runs. *(Changed after review of PR #65.)*
- The transcript is not refreshed from the final master: it costs as many
  Auphonic credits as a full render. `pod transcript-refresh` stays as a manual
  command. *(Changed 2026-12-28; restoring it is tracked in #59.)*
- `--master` is accepted only when the session is waiting for the edited mix.
- When a step fails, `pod next` stops, prints the error, and prints the existing
  manual command for that step. It adds no recovery behaviour of its own.
- Re-running `pod next` after a stop or failure resumes from saved session
  state. It never repeats a step the session records as done.

## Goals

- Ingested session to Cubase workspace: one command (two with preview).
- Edited mix to Podbean draft: one command.
- Every existing command keeps working unchanged as the manual path.

## Non-goals

- Publishing. The flow ends at an unpublished draft for now. Publishing is the
  intended next checkpoint (`pod next` on a session with a draft), designed
  separately.
- New crash-recovery machinery: the Podbean pending-submission protocol, session
  locks, and `auphonic-sync` changes from PR #58 stay out. Each is a separate
  issue if wanted.
- Printing guidance after every manual command (#57).
- Batch processing of several sessions (#12).

## Anti-goal

A change that needs edits across the existing Auphonic and Podbean modules to
work. PR #58 stalled on exactly that. `pod next` calls the functions the manual
commands already call.

## Approaches

1. **Thin orchestrator over existing step functions (chosen).** A pure
   next-step resolver reads session state and names the next step; `pod next`
   loops over it. Small, testable without providers, and leaves manual commands
   untouched. Its recovery is only as good as the manual commands' recovery.
2. **Revive PR #58 as planned (three PRs with its recovery work).** Strongest
   interruption handling, but three of five restart tests still failed after
   three review rounds, and it skips the preview stop.
3. **Grouped commands (`pod prepare`, `pod edit`, `pod publish`).** Explicit,
   but the operator still has to remember which one comes next, which is the
   original complaint.

## Reused from `codex/issue-10-continue`

- `guidance.py` next-step resolver, minus the pending-draft branches, plus the
  preview stop.
- `preedit.py` pre-edit advance, split so it can stop after offsets.
- The `epNN` export lookup for `--master`.

## Delivery

Three PRs, each usable on its own:

1. Resolver, `pod next` through the workspace stop, `--preview`, and
   `pod status` printing the same next step.
2. `pod next --master` through the draft.
3. Accept a Cozytrack id so ingest is part of the first run. *(My call.)*

Open PRs #55 and #62 touch `auphonic.py` and `cli.py`; because `pod next` only
calls existing functions, the overlap is limited to `cli.py`.

## Left to the builder

- Output wording and layout.
- Whether `--preview` reuses the existing `auphonic_previewed` status as the
  stop marker (expected) or needs anything more.
