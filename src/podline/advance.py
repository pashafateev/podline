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
    start_prepared_session_with_auphonic,
)
from podline.config import AppConfig
from podline.guidance import NextStep, next_step
from podline.models import ArtifactKind, RuntimePaths, SessionRecord
from podline.repository import get_session, list_media_artifacts

_STEP_ERRORS = (AuphonicError, ArtifactError)
# Actions `advance` carries out itself; everything else is a stop.
RUNNABLE_ACTIONS = frozenset({"prepare", "pre_render", "render"})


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
    master_path: Optional[Path] = None,
    logger: Optional[logging.Logger] = None,
    auphonic_client=None,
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

    previous_action = None
    while True:
        session = current()
        step = next_step(db_file, session)
        if step.action not in RUNNABLE_ACTIONS:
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
        try:
            if step.action == "prepare":
                prepare_session_with_auphonic(client=auphonic_client, **common)
            elif step.action == "pre_render":
                if _spoken_track_count(db_file, uid) >= 2:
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
                start_prepared_session_with_auphonic(
                    runtime_paths=runtime_paths, client=auphonic_client, **common
                )
        except _STEP_ERRORS as exc:
            return stopped(error=str(exc), failed_step=step)


def _spoken_track_count(db_file: str, session_uid: str) -> int:
    tracks = list_media_artifacts(
        db_file, session_uid, kind=ArtifactKind.RAW_TRACK.value
    )
    return sum(1 for track in tracks if track.role != "mix")
