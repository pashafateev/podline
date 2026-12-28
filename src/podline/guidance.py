"""Work out a session's next production step from its saved state.

Reads only; performs no actions. ``pod next`` and ``pod status`` share it.
"""

import shlex
from dataclasses import dataclass
from typing import Optional, Sequence, Tuple

from podline.models import ArtifactKind, SessionRecord, SessionStatus
from podline.repository import get_episode, get_media_artifact

# Actions ``pod next`` can carry out itself.
RUNNABLE_ACTIONS = frozenset(
    {"prepare", "pre_render", "render", "refresh", "metadata", "draft"}
)


@dataclass(frozen=True)
class NextStep:
    action: str
    reason: str
    manual: Tuple[str, ...] = ()


def next_step(db_file: str, session: SessionRecord) -> NextStep:
    uid = session.session_uid
    status = session.status

    if status == SessionStatus.QUEUED.value:
        return NextStep(
            "prepare", "Prepare the Auphonic production.", ("auphonic-prepare", uid)
        )
    if status == SessionStatus.AUPHONIC_PREPARED.value:
        return NextStep(
            "pre_render",
            "Apply track offsets, then preview or render.",
            ("auphonic-offset", uid, "--apply"),
        )
    if status == SessionStatus.AUPHONIC_PREVIEWED.value:
        return NextStep(
            "render",
            "Render the previewed Auphonic production.",
            ("auphonic-start", uid),
        )
    if status == SessionStatus.AUPHONIC_STARTED.value:
        return NextStep(
            "blocked",
            "An Auphonic render was started and its outputs were not collected.",
            ("auphonic-sync", "--session", uid),
        )
    if status == SessionStatus.WAITING_FOR_FINALIZE.value:
        return NextStep(
            "await_master",
            "Edit the audio and export the finished mix.",
            ("finalize", uid, "--master", "EXPORT"),
        )
    if status == SessionStatus.READY_FOR_DRAFT.value:
        return _post_edit_step(db_file, session)
    if status == SessionStatus.DRAFT_CREATED.value:
        episode = get_episode(db_file, uid)
        destination = (episode.draft_url if episode else None) or "your Podbean dashboard"
        return NextStep(
            "done", f"Review the unpublished draft in Podbean: {destination}"
        )

    if status == SessionStatus.FAILED.value:
        stage = session.failed_at_stage or "an unknown stage"
        reason = f"The session failed at {stage}: {session.failure_reason or 'no reason recorded'}"
    else:
        reason = f"The session is in {status!r}, which needs a manual look."
    return NextStep("blocked", reason, ("status", uid))


def _post_edit_step(db_file: str, session: SessionRecord) -> NextStep:
    uid = session.session_uid
    episode = get_episode(db_file, uid)
    if episode is not None and episode.podbean_post_id:
        return NextStep(
            "blocked",
            "A Podbean draft id is saved but the session was not marked complete.",
            ("status", uid),
        )

    transcript = get_media_artifact(db_file, uid, kind=ArtifactKind.TRANSCRIPT.value)
    refreshed = (
        not session.transcript_refresh_production_id
        and transcript is not None
        and bool(transcript.source_id)
        and transcript.source_id != session.auphonic_production_id
    )
    if not refreshed:
        return NextStep(
            "refresh",
            "Refresh the transcript from the final master.",
            ("transcript-refresh", uid),
        )
    if episode is None or not episode.title or not episode.description:
        return NextStep(
            "metadata",
            "Generate the episode title and description.",
            ("episode-meta", uid),
        )
    return NextStep(
        "draft", "Create the unpublished Podbean draft.", ("podbean-draft", uid)
    )


def format_command(args: Sequence[str], config_arg: Optional[str] = None) -> str:
    parts = ["pod", *args]
    if config_arg:
        parts.extend(["--config", config_arg])
    return " ".join(shlex.quote(str(part)) for part in parts)
