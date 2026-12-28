"""Run a session's automatic steps until the operator is needed.

Calls the same step functions as the manual commands and adds no recovery
behaviour of its own: when a step fails, the run stops and reports it.
"""

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from podline.artifacts import ArtifactError
from podline.auphonic import (
    AuphonicError,
    offset_session_auphonic_production,
    prepare_session_with_auphonic,
    preview_prepared_session_with_auphonic,
    refresh_transcript_with_auphonic,
    start_prepared_session_with_auphonic,
)
from podline.config import AppConfig
from podline.episode_meta import EpisodeMetaError, generate_episode_metadata
from podline.finalize import FinalizeError, finalize_session
from podline.guidance import NextStep, next_step, offsets_needed
from podline.models import RuntimePaths, SessionRecord
from podline.podbean import PodbeanError, create_podbean_draft
from podline.repository import get_session

_STEP_ERRORS = (
    AuphonicError,
    ArtifactError,
    FinalizeError,
    EpisodeMetaError,
    PodbeanError,
)
# Actions `advance` carries out unprompted; everything else is a stop.
# `await_master` runs only when the caller supplies the edited mix.
RUNNABLE_ACTIONS = frozenset(
    {"prepare", "pre_render", "render", "refresh", "metadata", "draft"}
)
PREVIEW_NOT_APPLICABLE = "--preview only applies before the Auphonic render."
_PREVIEWABLE_ACTIONS = frozenset({"prepare", "pre_render", "render"})
MASTER_NOT_EXPECTED = (
    "--master is only accepted while the session is waiting for the edited mix."
)


@dataclass(frozen=True)
class AdvanceResult:
    session: SessionRecord
    step: NextStep
    preview_url: Optional[str] = None
    error: Optional[str] = None
    failed_step: Optional[NextStep] = None


def advance(
    *,
    config: AppConfig,
    runtime_paths: RuntimePaths,
    session: SessionRecord,
    preview: bool = False,
    preview_again: bool = False,
    master_path: Optional[Path] = None,
    logger: Optional[logging.Logger] = None,
    auphonic_client=None,
    podbean_client=None,
    openai_client=None,
    on_step: Callable[[NextStep], None] = lambda step: None,
) -> AdvanceResult:
    db_file = runtime_paths.db_file
    uid = session.session_uid

    def current() -> SessionRecord:
        refreshed = get_session(db_file, uid)
        if refreshed is None:
            raise RuntimeError(f"Session disappeared: {uid}")
        return refreshed

    def stopped(**extra) -> AdvanceResult:
        latest = current()
        return AdvanceResult(session=latest, step=next_step(db_file, latest), **extra)

    if preview_again:
        # An explicit preview request must never run paid or outward steps:
        # refuse it anywhere past the render stage, and alongside a master.
        first = next_step(db_file, current())
        if master_path is not None or first.action not in _PREVIEWABLE_ACTIONS:
            return stopped(error=PREVIEW_NOT_APPLICABLE)

    if master_path is not None:
        first = next_step(db_file, current())
        if first.action != "await_master":
            return stopped(error=MASTER_NOT_EXPECTED)

    previous_action = None
    while True:
        session = current()
        step = next_step(db_file, session)
        finalizing = step.action == "await_master" and master_path is not None
        if step.action not in RUNNABLE_ACTIONS and not finalizing:
            return AdvanceResult(session=session, step=step)
        if step.action == previous_action:
            return AdvanceResult(
                session=session,
                step=step,
                error="The step finished but the session did not advance.",
                failed_step=step,
            )
        previous_action = step.action
        on_step(step)

        common = dict(config=config, db_file=db_file, session=session, logger=logger)
        post_edit = dict(
            config=config, runtime_paths=runtime_paths, db_file=db_file, session=session
        )
        try:
            if finalizing:
                finalize_session(master_path=master_path, **post_edit)
                master_path = None
            elif step.action == "refresh":
                refresh_transcript_with_auphonic(
                    client=auphonic_client, logger=logger, **post_edit
                )
            elif step.action == "metadata":
                generate_episode_metadata(client=openai_client, **post_edit)
            elif step.action == "draft":
                create_podbean_draft(client=podbean_client, **post_edit)
            elif step.action == "prepare":
                prepare_session_with_auphonic(client=auphonic_client, **common)
            elif step.action == "pre_render":
                if offsets_needed(db_file, uid):
                    offset_session_auphonic_production(
                        config=config,
                        runtime_paths=runtime_paths,
                        db_file=db_file,
                        session=session,
                        apply=True,
                        client=auphonic_client,
                    )
                if preview:
                    shown = preview_prepared_session_with_auphonic(
                        client=auphonic_client, **common
                    )
                    return stopped(preview_url=shown.details.get("edit_page") or None)
                start_prepared_session_with_auphonic(
                    runtime_paths=runtime_paths,
                    client=auphonic_client,
                    allow_unpreviewed=True,
                    **common,
                )
            elif step.action == "render":
                if preview_again:
                    # The operator asked for the preview explicitly: show it
                    # again and never start paid processing on this run.
                    shown = preview_prepared_session_with_auphonic(
                        client=auphonic_client, **common
                    )
                    return stopped(preview_url=shown.details.get("edit_page") or None)
                start_prepared_session_with_auphonic(
                    runtime_paths=runtime_paths, client=auphonic_client, **common
                )
        except _STEP_ERRORS as exc:
            return stopped(error=str(exc), failed_step=step)
