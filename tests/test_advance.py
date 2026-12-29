from pathlib import Path

import pytest

from podline.advance import advance
from podline.auphonic import AuphonicError
from podline.ingest import import_local_folder
from podline.repository import get_session

from test_workflow_s3 import (
    WorkflowAuphonicClient,
    WorkflowOpenAIClient,
    WorkflowPodbeanClient,
)


class PreEditOpenAIClient(WorkflowOpenAIClient):
    """Accepts only the pre-edit transcript: `pod next` never refreshes it."""

    expected_transcript = "Original transcript"


class RecordingAuphonicClient(WorkflowAuphonicClient):
    def __init__(self) -> None:
        super().__init__()
        self.offset_updates = []
        self.fail_start = False

    def update_multi_input_file_offset(self, production_id, track_id, offset):
        self.offset_updates.append((track_id, offset))
        return super().update_multi_input_file_offset(production_id, track_id, offset)

    def start_production(self, production_id):
        if self.fail_start:
            raise AuphonicError("boom")
        super().start_production(production_id)


@pytest.fixture
def flow(moto_s3, app_config_factory, runtime_factory, tmp_path: Path):
    config = app_config_factory(tmp_path, podbean_enabled=True)
    paths = runtime_factory(config)
    folder = tmp_path / "recordings" / "010124_013143"
    folder.mkdir(parents=True)
    (folder / "010124_013143_Tr1.WAV").write_bytes(b"track-one-bytes")
    (folder / "010124_013143_Tr2.WAV").write_bytes(b"track-two-bytes-longer")
    durations = {"Tr1": 101.5, "Tr2": 99.699}
    session, _created = import_local_folder(
        config=config,
        runtime_paths=paths,
        db_file=paths.db_file,
        folder=folder,
        duration_probe=lambda path: durations[path.stem.rsplit("_", 1)[-1]],
    )
    return config, paths, session, RecordingAuphonicClient()


def _advance(flow, **kwargs):
    config, paths, session, client = flow
    current = get_session(paths.db_file, session.session_uid)
    return advance(
        config=config,
        runtime_paths=paths,
        session=current,
        auphonic_client=client,
        **kwargs,
    )


def test_queued_session_runs_to_workspace(flow):
    client = flow[3]
    seen = []

    result = _advance(flow, on_step=lambda step: seen.append(step.action))

    assert result.error is None
    assert result.session.status == "waiting_for_finalize"
    assert result.step.action == "await_master"
    assert result.preview_url is None
    assert client.started == ["prod-flow"]
    assert client.offset_updates
    assert seen == ["prepare", "pre_render"]


def test_preview_stops_before_render(flow):
    client = flow[3]

    result = _advance(flow, preview=True)

    assert result.error is None
    assert result.session.status == "auphonic_previewed"
    assert result.preview_url == "https://example.test/edit/prod-flow"
    assert result.step.action == "render"
    assert client.started == []
    assert client.offset_updates


def test_run_after_preview_renders_without_reapplying_offsets(flow):
    client = flow[3]
    _advance(flow, preview=True)
    updates_before = list(client.offset_updates)

    result = _advance(flow, preview=True)

    assert result.error is None
    assert result.session.status == "waiting_for_finalize"
    assert result.preview_url is None
    assert client.offset_updates == updates_before
    assert client.started == ["prod-flow"]


def test_single_speaker_session_skips_offsets(
    moto_s3, app_config_factory, runtime_factory, session_factory, artifact_registrar, tmp_path
):
    config = app_config_factory(tmp_path)
    paths = runtime_factory(config)
    session = session_factory(
        paths.db_file, status="auphonic_prepared", auphonic_production_id="prod-flow"
    )
    track = tmp_path / "solo.wav"
    track.write_bytes(b"solo")
    artifact_registrar(
        paths.db_file,
        paths,
        session_uid=session.session_uid,
        kind="raw_track",
        role="host1",
        path=track,
        duration_seconds=10.0,
    )
    client = RecordingAuphonicClient()

    result = advance(
        config=config, runtime_paths=paths, session=session, auphonic_client=client
    )

    assert result.error is None
    assert client.offset_updates == []
    assert result.session.status == "waiting_for_finalize"


def test_step_failure_reports_step_and_stops(flow):
    client = flow[3]
    client.fail_start = True

    result = _advance(flow)

    assert result.error == "boom"
    assert result.failed_step.action == "pre_render"
    assert result.session.status == "failed"
    assert result.step.action == "blocked"


def test_started_session_is_not_touched(
    app_config_factory, runtime_factory, session_factory, tmp_path
):
    config = app_config_factory(tmp_path)
    paths = runtime_factory(config)
    session = session_factory(
        paths.db_file, status="auphonic_started", auphonic_production_id="prod-flow"
    )
    client = RecordingAuphonicClient()

    result = advance(
        config=config, runtime_paths=paths, session=session, auphonic_client=client
    )

    assert result.error is None
    assert result.step.action == "blocked"
    assert result.step.manual == ("auphonic-sync", "--session", session.session_uid)
    assert client.started == []


def test_edit_stop_waits_without_a_master(
    app_config_factory, runtime_factory, session_factory, tmp_path
):
    config = app_config_factory(tmp_path)
    paths = runtime_factory(config)
    session = session_factory(paths.db_file, status="waiting_for_finalize")

    result = advance(config=config, runtime_paths=paths, session=session)

    assert result.error is None
    assert result.step.action == "await_master"
    assert result.session.status == "waiting_for_finalize"


class CountingPodbeanClient(WorkflowPodbeanClient):
    def __init__(self) -> None:
        super().__init__()
        self.drafts = 0

    def create_draft_episode(self, access_token, **kwargs):
        self.drafts += 1
        return super().create_draft_episode(access_token, **kwargs)


@pytest.fixture
def edited(flow):
    """A session at the edit stop with an exported master in its workspace."""
    config, paths, session, client = flow
    result = _advance(flow)
    assert result.session.status == "waiting_for_finalize"
    export = Path(paths.workspaces_dir) / session.session_uid / "sexdrunks_ep99_master.wav"
    export.write_bytes(b"edited-final-master")
    return flow, export, CountingPodbeanClient()


def test_master_runs_through_to_draft(edited):
    flow, export, podbean = edited
    client = flow[3]
    seen = []

    result = _advance(
        flow,
        master_path=export,
        podbean_client=podbean,
        openai_client=PreEditOpenAIClient(),
        on_step=lambda step: seen.append(step.action),
    )

    assert result.error is None
    assert result.session.status == "draft_created"
    assert result.step.action == "done"
    assert "https://podbean.test/pb-flow" in result.step.reason
    assert podbean.drafts == 1
    assert client.single_created == []
    assert seen == ["await_master", "metadata", "draft"]


def test_resume_after_metadata_failure_creates_one_draft(edited, monkeypatch):
    flow, export, podbean = edited
    client = flow[3]
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    failed = _advance(flow, master_path=export, podbean_client=podbean)

    assert "OPENAI_API_KEY" in failed.error
    assert failed.failed_step.action == "metadata"
    assert failed.step.action == "metadata"
    assert failed.session.status == "ready_for_draft"

    result = _advance(
        flow, podbean_client=podbean, openai_client=PreEditOpenAIClient()
    )

    assert result.error is None
    assert result.session.status == "draft_created"
    assert client.single_created == []
    assert podbean.drafts == 1


def test_done_session_submits_nothing(edited):
    flow, export, podbean = edited
    _advance(
        flow,
        master_path=export,
        podbean_client=podbean,
        openai_client=PreEditOpenAIClient(),
    )

    result = _advance(flow, podbean_client=podbean, openai_client=PreEditOpenAIClient())

    assert result.error is None
    assert result.step.action == "done"
    assert podbean.drafts == 1


def test_master_rejected_when_not_waiting(flow, tmp_path):
    client = flow[3]
    export = tmp_path / "export.wav"
    export.write_bytes(b"x")

    result = _advance(flow, master_path=export)

    assert result.error == (
        "--master is only accepted while the session is waiting for the edited mix."
    )
    assert result.session.status == "queued"
    assert client.tracks == []


def test_offsets_are_not_reapplied_after_failed_start_and_sync(flow):
    """A failed render followed by `auphonic-sync` returns the session to
    `auphonic_prepared`; edits made at the preview stop must still survive."""
    from podline.auphonic import reconcile_production_to_session

    config, paths, session, client = flow
    _advance(flow, preview=True)
    updates_before = list(client.offset_updates)
    client.fail_start = True
    assert _advance(flow).session.status == "failed"
    reconcile_production_to_session(
        config=config,
        runtime_paths=paths,
        db_file=paths.db_file,
        production_id="prod-flow",
        session=get_session(paths.db_file, session.session_uid),
        client=client,
    )
    assert get_session(paths.db_file, session.session_uid).status == "auphonic_prepared"
    client.fail_start = False

    result = _advance(flow)

    assert result.session.status == "waiting_for_finalize"
    assert client.offset_updates == updates_before


def test_explicit_preview_on_previewed_session_never_renders(flow):
    client = flow[3]
    _advance(flow, preview=True)
    updates_before = list(client.offset_updates)

    result = _advance(flow, preview=True, preview_again=True)

    assert result.error is None
    assert result.session.status == "auphonic_previewed"
    assert result.preview_url == "https://example.test/edit/prod-flow"
    assert client.started == []
    assert client.offset_updates == updates_before


def test_explicit_preview_after_editing_runs_nothing(edited):
    from podline.finalize import finalize_session

    flow, export, podbean = edited
    config, paths, session, client = flow
    finalize_session(
        config=config,
        runtime_paths=paths,
        db_file=paths.db_file,
        session=get_session(paths.db_file, session.session_uid),
        master_path=export,
    )

    result = _advance(
        flow,
        preview=True,
        preview_again=True,
        podbean_client=podbean,
        openai_client=PreEditOpenAIClient(),
    )

    assert result.error == "--preview only applies before the Auphonic render."
    assert result.session.status == "ready_for_draft"
    assert client.single_created == []
    assert podbean.drafts == 0


def test_explicit_preview_with_master_runs_nothing(edited):
    flow, export, podbean = edited
    client = flow[3]

    result = _advance(
        flow,
        preview=True,
        preview_again=True,
        master_path=export,
        podbean_client=podbean,
        openai_client=PreEditOpenAIClient(),
    )

    assert result.error == "--preview only applies before the Auphonic render."
    assert result.session.status == "waiting_for_finalize"
    assert client.single_created == []
    assert podbean.drafts == 0


def test_configured_preview_default_does_not_block_post_edit_steps(edited):
    flow, export, podbean = edited

    result = _advance(
        flow,
        preview=True,
        master_path=export,
        podbean_client=podbean,
        openai_client=PreEditOpenAIClient(),
    )

    assert result.error is None
    assert result.session.status == "draft_created"
