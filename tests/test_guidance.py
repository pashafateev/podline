import pytest

from podline.db import connect
from podline.guidance import format_command, next_step
from podline.repository import get_session, upsert_episode_metadata


@pytest.fixture
def paths(tmp_path, app_config_factory, runtime_factory):
    return runtime_factory(app_config_factory(tmp_path))


def _transcript(artifact_registrar, paths, tmp_path, session, source_id):
    path = tmp_path / "transcript.vtt"
    path.write_text("WEBVTT\n", encoding="utf-8")
    artifact_registrar(
        paths.db_file,
        paths,
        session_uid=session.session_uid,
        kind="transcript",
        path=path,
        source_provider="auphonic",
        source_id=source_id,
    )


@pytest.mark.parametrize(
    "status,action,manual_head",
    [
        ("queued", "prepare", "auphonic-prepare"),
        ("auphonic_previewed", "render", "auphonic-start"),
        ("auphonic_started", "blocked", "auphonic-sync"),
        ("waiting_for_finalize", "await_master", "finalize"),
        ("failed", "blocked", "status"),
        ("finalize_started", "blocked", "status"),
    ],
)
def test_next_step_by_status(paths, session_factory, status, action, manual_head):
    session = session_factory(paths.db_file, status=status)

    step = next_step(paths.db_file, session)

    assert step.action == action
    assert step.manual[0] == manual_head
    assert session.session_uid in step.manual
    assert step.reason


def test_failed_session_reason_includes_failure(paths, session_factory):
    session = session_factory(paths.db_file, status="failed")
    with connect(paths.db_file) as connection:
        connection.execute("UPDATE sessions SET failure_reason = 'upstream exploded'")
        connection.commit()

    step = next_step(paths.db_file, get_session(paths.db_file, session.session_uid))

    assert "upstream exploded" in step.reason


def test_ready_for_draft_with_pre_edit_transcript_needs_refresh(
    paths, session_factory, artifact_registrar, tmp_path
):
    session = session_factory(
        paths.db_file, status="ready_for_draft", auphonic_production_id="prod-1"
    )
    _transcript(artifact_registrar, paths, tmp_path, session, "prod-1")

    step = next_step(paths.db_file, session)

    assert step.action == "refresh"
    assert step.manual == ("transcript-refresh", session.session_uid)


def test_ready_for_draft_without_transcript_needs_refresh(paths, session_factory):
    session = session_factory(paths.db_file, status="ready_for_draft")

    assert next_step(paths.db_file, session).action == "refresh"


def test_ready_for_draft_with_refresh_in_flight_needs_refresh(
    paths, session_factory, artifact_registrar, tmp_path
):
    session = session_factory(
        paths.db_file,
        status="ready_for_draft",
        auphonic_production_id="prod-1",
        transcript_refresh_production_id="prod-refresh",
    )
    _transcript(artifact_registrar, paths, tmp_path, session, "prod-old-refresh")

    assert next_step(paths.db_file, session).action == "refresh"


def test_ready_for_draft_refreshed_without_metadata_needs_metadata(
    paths, session_factory, artifact_registrar, tmp_path
):
    session = session_factory(
        paths.db_file, status="ready_for_draft", auphonic_production_id="prod-1"
    )
    _transcript(artifact_registrar, paths, tmp_path, session, "prod-refresh")

    step = next_step(paths.db_file, session)

    assert step.action == "metadata"
    assert step.manual == ("episode-meta", session.session_uid)


def test_ready_for_draft_with_metadata_needs_draft(
    paths, session_factory, artifact_registrar, tmp_path
):
    session = session_factory(
        paths.db_file, status="ready_for_draft", auphonic_production_id="prod-1"
    )
    _transcript(artifact_registrar, paths, tmp_path, session, "prod-refresh")
    upsert_episode_metadata(
        paths.db_file, session_uid=session.session_uid, title="T", description="D"
    )

    step = next_step(paths.db_file, session)

    assert step.action == "draft"
    assert step.manual == ("podbean-draft", session.session_uid)


def test_ready_for_draft_with_saved_draft_id_is_blocked(paths, session_factory):
    session = session_factory(paths.db_file, status="ready_for_draft")
    upsert_episode_metadata(
        paths.db_file, session_uid=session.session_uid, title="T", description="D"
    )
    with connect(paths.db_file) as connection:
        connection.execute("UPDATE episodes SET podbean_post_id = '123'")
        connection.commit()

    step = next_step(paths.db_file, session)

    assert step.action == "blocked"
    assert step.manual == ("status", session.session_uid)


def test_draft_created_is_done_with_link(paths, session_factory):
    session = session_factory(paths.db_file, status="draft_created")
    upsert_episode_metadata(
        paths.db_file, session_uid=session.session_uid, title="T", description="D"
    )
    with connect(paths.db_file) as connection:
        connection.execute(
            "UPDATE episodes SET podbean_post_id = '123', draft_url = 'https://example.test/draft'"
        )
        connection.commit()

    step = next_step(paths.db_file, session)

    assert step.action == "done"
    assert "https://example.test/draft" in step.reason
    assert step.manual == ()


def test_draft_created_without_link_points_at_dashboard(paths, session_factory):
    session = session_factory(paths.db_file, status="draft_created")

    assert "your Podbean dashboard" in next_step(paths.db_file, session).reason


def test_format_command_quotes_config():
    assert (
        format_command(("status", "abc"), "my cfg.yaml")
        == "pod status abc --config 'my cfg.yaml'"
    )


def test_format_command_without_config():
    assert format_command(("auphonic-sync", "--session", "abc")) == (
        "pod auphonic-sync --session abc"
    )


def _raw_tracks(artifact_registrar, paths, tmp_path, session, count):
    for index in range(count):
        path = tmp_path / f"track{index}.wav"
        path.write_bytes(b"audio%d" % index)
        artifact_registrar(
            paths.db_file,
            paths,
            session_uid=session.session_uid,
            kind="raw_track",
            role=f"host{index + 1}",
            path=path,
        )


def _event(paths, session, from_state, to_state):
    with connect(paths.db_file) as connection:
        connection.execute(
            "INSERT INTO events (session_uid, from_state, to_state, timestamp, detail)"
            " VALUES (?, ?, ?, 'now', 'test')",
            (session.session_uid, from_state, to_state),
        )
        connection.commit()


def test_prepared_multitrack_session_needs_offsets(
    paths, session_factory, artifact_registrar, tmp_path
):
    session = session_factory(paths.db_file, status="auphonic_prepared")
    _raw_tracks(artifact_registrar, paths, tmp_path, session, 2)

    step = next_step(paths.db_file, session)

    assert step.action == "pre_render"
    assert step.manual == ("auphonic-offset", session.session_uid, "--apply")


def test_prepared_single_track_session_is_not_sent_to_offsets(
    paths, session_factory, artifact_registrar, tmp_path
):
    session = session_factory(paths.db_file, status="auphonic_prepared")
    _raw_tracks(artifact_registrar, paths, tmp_path, session, 1)

    step = next_step(paths.db_file, session)

    assert step.action == "pre_render"
    assert step.manual == ("auphonic-preview", session.session_uid)


def test_prepared_session_previewed_earlier_is_not_sent_to_offsets(
    paths, session_factory, artifact_registrar, tmp_path
):
    """Returned to `auphonic_prepared` by sync after a failed start: the
    operator may have edited offsets at the preview, so never suggest
    re-applying them."""
    session = session_factory(paths.db_file, status="auphonic_prepared")
    _raw_tracks(artifact_registrar, paths, tmp_path, session, 2)
    _event(paths, session, "queued", "auphonic_prepared")
    _event(paths, session, "auphonic_prepared", "auphonic_previewed")
    _event(paths, session, "failed", "auphonic_prepared")

    step = next_step(paths.db_file, session)

    assert step.manual == ("auphonic-preview", session.session_uid)


def test_fresh_prepare_after_reset_needs_offsets_again(
    paths, session_factory, artifact_registrar, tmp_path
):
    session = session_factory(paths.db_file, status="auphonic_prepared")
    _raw_tracks(artifact_registrar, paths, tmp_path, session, 2)
    _event(paths, session, "queued", "auphonic_prepared")
    _event(paths, session, "auphonic_prepared", "auphonic_previewed")
    _event(paths, session, "queued", "auphonic_prepared")

    step = next_step(paths.db_file, session)

    assert step.manual == ("auphonic-offset", session.session_uid, "--apply")


def test_existing_metadata_is_not_discarded_by_an_automatic_refresh(
    paths, session_factory, artifact_registrar, tmp_path
):
    """Refreshing the transcript deletes the saved title and description, so
    with metadata already present the operator must choose."""
    session = session_factory(
        paths.db_file, status="ready_for_draft", auphonic_production_id="prod-1"
    )
    _transcript(artifact_registrar, paths, tmp_path, session, "prod-1")
    upsert_episode_metadata(
        paths.db_file, session_uid=session.session_uid, title="Mine", description="Kept"
    )

    step = next_step(paths.db_file, session)

    assert step.action == "blocked"
    assert step.manual == ()
    assert dict(step.choices) == {
        "Refresh the transcript (discards the saved title and description)": (
            "transcript-refresh",
            session.session_uid,
        ),
        "Keep them and create the draft with the current transcript": (
            "podbean-draft",
            session.session_uid,
        ),
    }


def test_refresh_in_flight_resumes_even_with_metadata(
    paths, session_factory, artifact_registrar, tmp_path
):
    session = session_factory(
        paths.db_file,
        status="ready_for_draft",
        auphonic_production_id="prod-1",
        transcript_refresh_production_id="prod-refresh",
    )
    _transcript(artifact_registrar, paths, tmp_path, session, "prod-1")
    upsert_episode_metadata(
        paths.db_file, session_uid=session.session_uid, title="T", description="D"
    )

    assert next_step(paths.db_file, session).action == "refresh"
