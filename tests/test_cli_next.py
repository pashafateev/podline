import logging
import shlex
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from podline import cli
from podline.advance import AdvanceResult
from podline.config import WorkflowConfig
from podline.guidance import NextStep, next_step
from podline.repository import get_session

runner = CliRunner()


@pytest.fixture
def harness(tmp_path, app_config_factory, runtime_factory, session_factory, monkeypatch):
    """A seeded runtime with `advance` replaced by a recorder.

    `outcome` maps the session to the AdvanceResult the fake returns; by
    default it reports the session's real next step and runs nothing.
    """

    class Harness:
        def __init__(self) -> None:
            self.config = app_config_factory(tmp_path)
            self.paths = runtime_factory(self.config)
            self.config_path = tmp_path / "show config.yaml"
            self.config_path.touch()
            self.calls = []
            self.outcome = None
            self.opened = []

        def seed(self, status, **kwargs):
            return session_factory(self.paths.db_file, status=status, **kwargs)

        def invoke(self, command, *args):
            return runner.invoke(
                cli.app, [command, *args, "--config", str(self.config_path)]
            )

        @property
        def quoted_config(self):
            return shlex.quote(str(self.config_path))

    h = Harness()

    def fake_advance(**kwargs):
        h.calls.append(kwargs)
        session = get_session(h.paths.db_file, kwargs["session"].session_uid)
        if h.outcome is not None:
            return h.outcome(session)
        return AdvanceResult(session=session, step=next_step(h.paths.db_file, session))

    monkeypatch.setattr(
        cli, "_bootstrap", lambda *a, **kw: (h.config, h.paths, logging.getLogger("t"))
    )
    monkeypatch.setattr(cli, "advance", fake_advance)
    monkeypatch.setattr(
        cli.webbrowser, "open", lambda url: h.opened.append(url) or True
    )
    return h


def test_next_passes_config_default_for_preview(harness):
    harness.config = replace(
        harness.config, workflow=WorkflowConfig(preview_before_render=True)
    )
    harness.seed("queued")

    harness.invoke("next", "@1")

    assert harness.calls[0]["preview"] is True


def test_next_defaults_to_no_preview(harness):
    harness.seed("queued")

    harness.invoke("next", "@1")

    assert harness.calls[0]["preview"] is False


def test_no_preview_flag_overrides_config(harness):
    harness.config = replace(
        harness.config, workflow=WorkflowConfig(preview_before_render=True)
    )
    harness.seed("queued")

    harness.invoke("next", "@1", "--no-preview")

    assert harness.calls[0]["preview"] is False


def test_preview_flag_overrides_config(harness):
    harness.seed("queued")

    harness.invoke("next", "@1", "--preview")

    assert harness.calls[0]["preview"] is True


def test_next_prints_workspace_at_edit_stop(harness):
    session = harness.seed("waiting_for_finalize")

    result = harness.invoke("next", "@1")

    assert result.exit_code == 0, result.output
    workspace = Path(harness.paths.workspaces_dir) / session.session_uid
    assert str(workspace) in result.stdout
    assert f"pod next {session.session_uid} --master EXPORT" in result.stdout
    assert harness.quoted_config in result.stdout


def test_next_opens_preview_and_prints_next(harness):
    session = harness.seed("auphonic_previewed", auphonic_production_id="prod-1")
    harness.outcome = lambda s: AdvanceResult(
        session=s,
        step=next_step(harness.paths.db_file, s),
        preview_url="https://example.test/edit/prod-1",
    )

    result = harness.invoke("next", "@1", "--preview")

    assert result.exit_code == 0, result.output
    assert harness.opened == ["https://example.test/edit/prod-1"]
    assert "https://example.test/edit/prod-1" in result.stdout
    assert f"pod next {session.session_uid} --config" in result.stdout


def test_next_failure_prints_manual_command(harness):
    session = harness.seed("failed")
    harness.outcome = lambda s: AdvanceResult(
        session=s,
        step=next_step(harness.paths.db_file, s),
        error="boom",
        failed_step=NextStep("pre_render", "x", ("auphonic-offset", s.session_uid)),
    )

    result = harness.invoke("next", "@1")

    assert result.exit_code == 1
    assert "Stopped: boom" in result.stdout
    assert (
        f"pod status {session.session_uid} --config {harness.quoted_config}"
        in result.stdout
    )


def test_next_blocked_session_exits_nonzero_with_manual_command(harness):
    session = harness.seed("auphonic_started", auphonic_production_id="prod-1")

    result = harness.invoke("next", "@1")

    assert result.exit_code == 1
    assert f"pod auphonic-sync --session {session.session_uid}" in result.stdout


def test_master_rejected_outside_edit_stop(harness):
    harness.seed("queued")

    result = harness.invoke("next", "@1", "--master", "ep52")

    assert result.exit_code == 1
    assert (
        "--master is only accepted while the session is waiting for the edited mix."
        in result.stdout
    )
    assert harness.calls == []


def test_next_unknown_session(harness):
    result = harness.invoke("next", "@4")

    assert result.exit_code == 1
    assert "Session not found" in result.stdout
    assert harness.calls == []


def test_status_prints_next_step(harness):
    session = harness.seed("queued")

    result = harness.invoke("status", "@1")

    assert result.exit_code == 0, result.output
    assert (
        f"pod next {session.session_uid} --config {harness.quoted_config}"
        in result.stdout
    )


def test_status_prints_manual_command_when_blocked(harness):
    session = harness.seed("auphonic_started", auphonic_production_id="prod-1")

    result = harness.invoke("status", "@1")

    assert result.exit_code == 0, result.output
    assert f"pod auphonic-sync --session {session.session_uid}" in result.stdout


def test_status_at_edit_stop_points_at_next_with_master(harness):
    session = harness.seed("waiting_for_finalize")

    result = harness.invoke("status", "@1")

    assert f"pod next {session.session_uid} --master EXPORT" in result.stdout


def test_status_done_has_no_command(harness):
    harness.seed("draft_created")

    result = harness.invoke("status", "@1")

    assert "Review the unpublished draft" in result.stdout
    assert "pod next" not in result.stdout


def test_next_master_resolves_and_passes_path(harness):
    session = harness.seed("waiting_for_finalize")
    workspace = Path(harness.paths.workspaces_dir) / session.session_uid
    workspace.mkdir(parents=True)
    export = workspace / "sexdrunks_ep52_master.mp3"
    export.write_bytes(b"x")

    harness.invoke("next", "@1", "--master", "ep52")

    assert harness.calls[0]["master_path"] == export


def test_next_master_unresolvable_stops(harness):
    harness.config = replace(
        harness.config,
        paths=replace(harness.config.paths, cubase_projects_root=Path("/nonexistent/cubase")),
    )
    harness.seed("waiting_for_finalize")

    result = harness.invoke("next", "@1", "--master", "ep52")

    assert result.exit_code == 1
    assert "Stopped: No export found for ep52" in result.stdout
    assert harness.calls == []


def test_next_at_draft_prints_review_link(harness):
    from podline.db import connect
    from podline.repository import upsert_episode_metadata

    session = harness.seed("draft_created")
    upsert_episode_metadata(
        harness.paths.db_file, session_uid=session.session_uid, title="T", description="D"
    )
    with connect(harness.paths.db_file) as connection:
        connection.execute(
            "UPDATE episodes SET podbean_post_id = '1', draft_url = 'https://example.test/draft'"
        )
        connection.commit()

    result = harness.invoke("next", "@1")

    assert result.exit_code == 0, result.output
    assert "https://example.test/draft" in result.stdout


def test_status_points_at_next_for_post_edit_steps(harness):
    session = harness.seed("ready_for_draft")

    result = harness.invoke("status", "@1")

    assert f"pod next {session.session_uid} --config" in result.stdout


@pytest.fixture
def ingest(harness, monkeypatch):
    """Cozytrack configured; `cozytrack_ingest_session` replaced by a recorder."""
    harness.config = replace(
        harness.config, cozytrack=replace(harness.config.cozytrack, api_key="key")
    )
    calls = []

    def fake_ingest(**kwargs):
        calls.append(kwargs)
        if harness.ingest_error is not None:
            raise harness.ingest_error
        return harness.seed("queued", session_uid="session-from-cozytrack")

    harness.ingest_error = None
    monkeypatch.setattr(cli, "cozytrack_ingest_session", fake_ingest)
    return calls


def test_next_ingests_unknown_id_then_advances(harness, ingest):
    result = harness.invoke("next", "ct-abc123")

    assert ingest[0]["cozytrack_session_id"] == "ct-abc123"
    assert ingest[0]["excluded_track_selectors"] == []
    assert harness.calls[0]["session"].session_uid == "session-from-cozytrack"
    assert "Ingested Cozytrack session ct-abc123 as session-from-cozytrack" in result.stdout


@pytest.mark.parametrize("arg", ["@9", "latest"])
def test_next_does_not_ingest_for_index_or_latest(harness, ingest, arg):
    result = harness.invoke("next", arg)

    assert result.exit_code == 1
    assert "Session not found" in result.stdout
    assert ingest == []


def test_next_ingest_failure_points_at_list_tracks(harness, ingest):
    from podline.cozytrack.ingest import CozytrackIngestError

    harness.ingest_error = CozytrackIngestError("too many active tracks")

    result = harness.invoke("next", "ct-abc123")

    assert result.exit_code == 1
    assert "Stopped: too many active tracks" in result.stdout
    assert "pod ct-ingest ct-abc123 --list-tracks --config" in result.stdout
    assert harness.calls == []


def test_next_without_cozytrack_key_reports_not_found(harness, monkeypatch):
    called = []
    monkeypatch.setattr(cli, "cozytrack_ingest_session", lambda **kw: called.append(kw))

    result = harness.invoke("next", "ct-abc123")

    assert result.exit_code == 1
    assert "Session not found" in result.stdout
    assert called == []


def test_next_with_known_session_does_not_ingest(harness, ingest):
    harness.seed("queued")

    harness.invoke("next", "session-test-1")

    assert ingest == []


def test_failure_prints_manual_command_not_pod_next(harness):
    session = harness.seed("ready_for_draft")
    harness.outcome = lambda s: AdvanceResult(
        session=s,
        step=NextStep("metadata", "x", ("episode-meta", s.session_uid)),
        error="OPENAI_API_KEY is required",
        failed_step=NextStep("metadata", "x", ("episode-meta", s.session_uid)),
    )

    result = harness.invoke("next", "@1")

    assert result.exit_code == 1
    assert f"Run manually: pod episode-meta {session.session_uid}" in result.stdout
    assert "pod next" not in result.stdout


def test_draft_failure_warns_to_check_podbean_first(harness):
    harness.seed("ready_for_draft")
    draft = lambda s: NextStep("draft", "x", ("podbean-draft", s.session_uid))
    harness.outcome = lambda s: AdvanceResult(
        session=s, step=draft(s), error="no episode id", failed_step=draft(s)
    )

    result = harness.invoke("next", "@1")

    assert "Check Podbean for an existing draft before retrying" in result.stdout


def test_unexpected_error_stops_cleanly(harness):
    session = harness.seed("queued")

    def explode(_session):
        raise RuntimeError("connection reset")

    harness.outcome = explode

    result = harness.invoke("next", "@1")

    assert result.exit_code == 1
    assert "Stopped: connection reset" in result.stdout
    assert f"Run manually: pod auphonic-prepare {session.session_uid}" in result.stdout


def test_master_with_untracked_id_is_rejected_before_ingest(harness, ingest):
    result = harness.invoke("next", "ct-abc123", "--master", "ep52")

    assert result.exit_code == 1
    assert "--master is only accepted" in result.stdout
    assert ingest == []


def test_explicit_preview_flag_asks_to_stop_even_if_already_previewed(harness):
    harness.seed("auphonic_previewed", auphonic_production_id="prod-1")

    harness.invoke("next", "@1", "--preview")

    assert harness.calls[0]["preview_again"] is True


def test_configured_preview_default_does_not_hold_a_previewed_session(harness):
    harness.config = replace(
        harness.config, workflow=WorkflowConfig(preview_before_render=True)
    )
    harness.seed("auphonic_previewed", auphonic_production_id="prod-1")

    harness.invoke("next", "@1")

    assert harness.calls[0]["preview"] is True
    assert harness.calls[0]["preview_again"] is False


def test_next_resumes_tracked_session_by_cozytrack_id_without_ingest(harness, ingest):
    session = harness.seed(
        "auphonic_prepared", auphonic_production_id="prod-1", cozytrack_session_id="ct-abc123"
    )

    harness.invoke("next", "ct-abc123")

    assert ingest == []
    assert harness.calls[0]["session"].session_uid == session.session_uid


def test_next_finalizes_tracked_session_by_cozytrack_id(harness, ingest):
    session = harness.seed("waiting_for_finalize", cozytrack_session_id="ct-abc123")
    workspace = Path(harness.paths.workspaces_dir) / session.session_uid
    workspace.mkdir(parents=True)
    export = workspace / "sexdrunks_ep52_master.mp3"
    export.write_bytes(b"x")

    result = harness.invoke("next", "ct-abc123", "--master", "ep52")

    assert result.exception is None, result.output
    assert ingest == []
    assert harness.calls[0]["master_path"] == export


def test_preview_with_master_is_rejected_before_anything_runs(harness, ingest):
    harness.seed("waiting_for_finalize")

    result = harness.invoke("next", "@1", "--preview", "--master", "ep52")

    assert result.exit_code == 1
    assert "--preview and --master cannot be combined" in result.stdout
    assert harness.calls == []
    assert ingest == []


def test_explicit_preview_past_render_reports_and_exits_nonzero(harness):
    session = harness.seed("ready_for_draft")
    harness.outcome = lambda s: AdvanceResult(
        session=s,
        step=next_step(harness.paths.db_file, s),
        error="--preview only applies before the Auphonic render.",
    )

    result = harness.invoke("next", "@1", "--preview")

    assert result.exit_code == 1
    assert "--preview only applies before the Auphonic render." in result.stdout
    assert f"pod next {session.session_uid}" in result.stdout


def test_preview_url_is_printed_even_if_the_browser_fails(harness, monkeypatch):
    session = harness.seed("auphonic_previewed", auphonic_production_id="prod-1")
    harness.outcome = lambda s: AdvanceResult(
        session=s,
        step=next_step(harness.paths.db_file, s),
        preview_url="https://example.test/edit/prod-1",
    )

    def broken_browser(url):
        raise cli.webbrowser.Error("no browser")

    monkeypatch.setattr(cli.webbrowser, "open", broken_browser)

    result = harness.invoke("next", "@1", "--preview")

    assert result.exit_code == 0, result.output
    assert "https://example.test/edit/prod-1" in result.stdout
    assert "Could not open a browser" in result.stdout
    assert f"pod next {session.session_uid}" in result.stdout


def test_preview_reports_when_no_browser_opened(harness, monkeypatch):
    harness.seed("auphonic_previewed", auphonic_production_id="prod-1")
    harness.outcome = lambda s: AdvanceResult(
        session=s,
        step=next_step(harness.paths.db_file, s),
        preview_url="https://example.test/edit/prod-1",
    )
    monkeypatch.setattr(cli.webbrowser, "open", lambda url: False)

    result = harness.invoke("next", "@1", "--preview")

    assert "Could not open a browser" in result.stdout


def test_interrupt_during_draft_warns_to_check_podbean(harness, monkeypatch):
    session = harness.seed("ready_for_draft")
    monkeypatch.setattr(
        cli,
        "next_step",
        lambda db_file, s: NextStep("draft", "x", ("podbean-draft", s.session_uid)),
    )

    def interrupt(_session):
        raise KeyboardInterrupt

    harness.outcome = interrupt

    result = harness.invoke("next", "@1")

    assert result.exit_code == 130
    assert "Check Podbean for an existing draft before retrying" in result.stdout
    assert f"pod status {session.session_uid}" in result.stdout


def test_interrupt_before_draft_step_has_no_podbean_warning(harness):
    harness.seed("queued")

    def interrupt(_session):
        raise KeyboardInterrupt

    harness.outcome = interrupt

    result = harness.invoke("next", "@1")

    assert result.exit_code == 130
    assert "Check Podbean" not in result.stdout


def test_blocked_step_with_choices_prints_each_command(harness):
    session = harness.seed("ready_for_draft")
    blocked = NextStep(
        "blocked",
        "A title and description are already saved.",
        (),
        (
            ("Refresh", ("transcript-refresh", session.session_uid)),
            ("Keep", ("podbean-draft", session.session_uid)),
        ),
    )
    harness.outcome = lambda s: AdvanceResult(session=s, step=blocked)

    result = harness.invoke("next", "@1")

    assert result.exit_code == 1
    assert (
        f"Refresh: pod transcript-refresh {session.session_uid} --config {harness.quoted_config}"
        in result.stdout
    )
    assert f"Keep: pod podbean-draft {session.session_uid} --config" in result.stdout


def test_queued_session_named_by_cozytrack_id_still_goes_through_ingest(harness, ingest):
    """Ingest heals a partially registered recording; before a production
    exists that is safe and must not be skipped."""
    harness.seed("queued", session_uid="session-from-cozytrack", cozytrack_session_id="ct-abc123")
    seeded = get_session(harness.paths.db_file, "session-from-cozytrack")
    ingest_calls = ingest
    harness.seed = lambda *a, **kw: seeded

    harness.invoke("next", "ct-abc123")

    assert ingest_calls[0]["cozytrack_session_id"] == "ct-abc123"
    assert harness.calls[0]["session"].session_uid == "session-from-cozytrack"


def test_master_with_queued_cozytrack_session_is_rejected_without_ingest(harness, ingest):
    harness.seed("queued", cozytrack_session_id="ct-abc123")

    result = harness.invoke("next", "ct-abc123", "--master", "ep52")

    assert result.exit_code == 1
    assert "--master is only accepted" in result.stdout
    assert ingest == []
    assert harness.calls == []
