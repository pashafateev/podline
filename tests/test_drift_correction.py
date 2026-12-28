"""Drift diagnosis and correction for tracks whose recorder clock ran off.

The numbers in the episode fixture come from session sd-ddc7865b (2026-12-07):
a Safari guest track (Tr3) came out 2.422 s short over a 77-minute take with
a continuous packet timeline. Stretching it so it spans its Cozytrack start to
the common stop was verified by ear.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from podline.auphonic import (
    AuphonicDriftError,
    AuphonicError,
    plan_session_auphonic_offset,
)
from podline.cozytrack.client import CozytrackSession, CozytrackTrack
from podline.drift_correction import (
    apply_drift_correction,
    apply_drift_corrections,
    stored_input_matches_key,
    stretch_filter,
    choose_check_windows,
    parse_rms_levels,
    plan_drift_correction,
    render_drift_corrected_track,
    speech_activity_from_levels,
)
from podline.repository import connect, get_media_artifact

EPISODE_TRACKS = [
    ("host1", "Tr1.webm", 4628.734, "host"),
    ("guest1", "Tr2.webm", 4627.442, "guest-a"),
    ("guest2", "Tr3.webm", 4624.100, "guest-b"),
]
EPISODE_CREATED_AT = [0.0, 1.084, 2.212]


class FakeCozytrackClient:
    def __init__(self, session: CozytrackSession) -> None:
        self.session = session

    def get_session(self, session_id: str) -> CozytrackSession:
        return self.session


class FakeAuphonicClient:
    def __init__(self, tracks=None) -> None:
        self.tracks = tracks or [
            {"id": "Host", "type": "multitrack", "input_file": "sessions/x/raw_track/a/Tr1.webm"},
            {"id": "Remote 1", "type": "multitrack", "input_file": "sessions/x/raw_track/b/Tr2.webm"},
            {"id": "Remote 2", "type": "multitrack", "input_file": "sessions/x/raw_track/c/Tr3.webm"},
        ]
        self.offset_updates = []
        self.attachments = []

    def get_production(self, production_id: str):
        return {
            "status_code": 200,
            "data": {
                "uuid": production_id,
                "status": 10,
                "status_string": "Production Not Started Yet",
                "start_allowed": True,
                "change_allowed": True,
                "multi_input_files": [dict(track) for track in self.tracks],
                "output_files": [],
            },
        }

    def attach_service_input(self, production_id, track_id, service_id, input_key):
        self.attachments.append((production_id, track_id, service_id, input_key))
        for track in self.tracks:
            if track["id"] == track_id:
                track["input_file"] = input_key
        return {"status_code": 200, "data": {}}

    def update_multi_input_file_offset(self, production_id, track_id, offset):
        self.offset_updates.append((production_id, track_id, offset))
        for track in self.tracks:
            if track["id"] == track_id:
                track["offset"] = offset
        return {"status_code": 200, "data": {"id": track_id, "offset": offset}}


def _episode_session(
    tmp_path,
    runtime_paths,
    session_factory,
    artifact_registrar,
    *,
    tracks=EPISODE_TRACKS,
    created_at_offsets=EPISODE_CREATED_AT,
):
    session = session_factory(
        runtime_paths.db_file,
        session_uid="sd-drift",
        status="auphonic_prepared",
        auphonic_production_id="prod-123",
        cozytrack_session_id="ct-drift",
    )
    ct_tracks = []
    for index, (role, filename, duration, participant_id) in enumerate(tracks, start=1):
        path = tmp_path / filename
        path.write_bytes(f"track-{index}".encode())
        source_id = f"ct-track-{index}"
        artifact_registrar(
            runtime_paths.db_file,
            runtime_paths,
            session_uid=session.session_uid,
            kind="raw_track",
            role=role,
            path=path,
            duration_seconds=duration,
            source_provider="cozytrack",
            source_id=source_id,
        )
        ct_tracks.append(
            CozytrackTrack(
                id=source_id,
                participant_name=role,
                status="complete",
                created_at=f"2026-12-05T15:03:{17.786 + created_at_offsets[index - 1]:06.3f}Z",
                participant_id=participant_id,
            )
        )
    return session, FakeCozytrackClient(
        CozytrackSession(
            id="ct-drift",
            name="Drift episode",
            status="ready",
            finalized_at="2026-12-05T16:30:00Z",
            tracks=ct_tracks,
        )
    )


# ---- Diagnosis in the existing offset check ----


def test_offset_check_names_drifting_track_with_amount_rate_and_fix(
    app_config_factory, runtime_factory, session_factory, artifact_registrar, tmp_path
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path, runtime_paths, session_factory, artifact_registrar
    )

    with pytest.raises(AuphonicDriftError) as excinfo:
        plan_session_auphonic_offset(
            config=config,
            runtime_paths=runtime_paths,
            db_file=runtime_paths.db_file,
            session=session,
            client=FakeAuphonicClient(),
            cozytrack_client=cozytrack,
        )

    message = str(excinfo.value)
    assert "Tr3.webm" in message
    assert "2.422s shorter" in message
    assert "31.4 ms/min" in message
    assert "524 ppm" in message
    assert "--correct-drift Tr3.webm" in message
    # Kept for operators and log searches that know the old wording.
    assert "createdAt" in message and "exceeds" in message
    flagged = [d for d in excinfo.value.diagnoses if d.flagged]
    assert [d.asset.filename for d in flagged] == ["Tr3.webm"]
    assert flagged[0].lost_seconds == pytest.approx(2.422, abs=1e-6)
    assert excinfo.value.reference.asset.filename == "Tr1.webm"


def test_offset_check_describes_a_long_track_as_gaining_time(
    app_config_factory, runtime_factory, session_factory, artifact_registrar, tmp_path
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path,
        runtime_paths,
        session_factory,
        artifact_registrar,
        tracks=[
            ("host1", "Tr1.webm", 100.0, "host"),
            ("guest1", "Tr2.webm", 99.0, "guest-a"),
            ("guest2", "Tr3.webm", 98.0, "guest-b"),
        ],
        created_at_offsets=[0.0, 1.0, 3.0],
    )

    with pytest.raises(AuphonicDriftError, match=r"Tr3\.webm is 1\.000s longer"):
        plan_session_auphonic_offset(
            config=config,
            runtime_paths=runtime_paths,
            db_file=runtime_paths.db_file,
            session=session,
            client=FakeAuphonicClient(),
            cozytrack_client=cozytrack,
        )


def test_offset_plan_uses_corrected_track_in_place_of_raw_track(
    app_config_factory, runtime_factory, session_factory, artifact_registrar, tmp_path
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path, runtime_paths, session_factory, artifact_registrar
    )
    corrected = tmp_path / "Tr3_drift_corrected.flac"
    corrected.write_bytes(b"corrected")
    artifact_registrar(
        runtime_paths.db_file,
        runtime_paths,
        session_uid=session.session_uid,
        kind="raw_track_corrected",
        role="guest2",
        path=corrected,
        duration_seconds=4626.522,
        source_provider="cozytrack",
        source_id="ct-track-3",
    )
    client = FakeAuphonicClient()
    client.tracks[2]["input_file"] = "sessions/x/raw_track_corrected/d/Tr3_drift_corrected.flac"

    plan = plan_session_auphonic_offset(
        config=config,
        runtime_paths=runtime_paths,
        db_file=runtime_paths.db_file,
        session=session,
        client=client,
        cozytrack_client=cozytrack,
    )

    assert [(t.asset.filename, t.track_id) for t in plan.targets] == [
        ("Tr2.webm", "Remote 1"),
        ("Tr3_drift_corrected.flac", "Remote 2"),
    ]
    assert [t.offset_seconds for t in plan.targets] == pytest.approx([1.292, 2.212])


# ---- Planning a correction ----


def test_plan_drift_correction_matches_hand_verified_episode_fix(
    app_config_factory, runtime_factory, session_factory, artifact_registrar, tmp_path
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path, runtime_paths, session_factory, artifact_registrar
    )

    plan = plan_drift_correction(
        config=config,
        runtime_paths=runtime_paths,
        db_file=runtime_paths.db_file,
        session=session,
        filename="tr3.webm",
        cozytrack_client=cozytrack,
    )

    assert plan.diagnosis.asset.filename == "Tr3.webm"
    assert plan.reference.asset.filename == "Tr1.webm"
    assert plan.start_offset_seconds == pytest.approx(2.212)
    assert plan.target_duration_seconds == pytest.approx(4626.522)
    # Same factor as the hand fix: asetrate=48000*4624.100/4626.522.
    assert plan.stretch_ratio == pytest.approx(4626.522 / 4624.100)
    assert plan.diagnosis.ppm == pytest.approx(523.8, abs=0.1)
    assert plan.corrected_filename == "Tr3_drift_corrected.flac"


@pytest.mark.parametrize(
    ("filename", "message"),
    [
        ("Tr1.webm", "reference"),
        ("Tr2.webm", "within"),
        ("Tr9.webm", "No spoken track named Tr9.webm"),
    ],
)
def test_plan_drift_correction_refuses_unsuitable_tracks(
    app_config_factory,
    runtime_factory,
    session_factory,
    artifact_registrar,
    tmp_path,
    filename,
    message,
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path, runtime_paths, session_factory, artifact_registrar
    )

    with pytest.raises(AuphonicError, match=message):
        plan_drift_correction(
            config=config,
            runtime_paths=runtime_paths,
            db_file=runtime_paths.db_file,
            session=session,
            filename=filename,
            cozytrack_client=cozytrack,
        )


def test_plan_drift_correction_refuses_implausible_drift(
    app_config_factory, runtime_factory, session_factory, artifact_registrar, tmp_path
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path,
        runtime_paths,
        session_factory,
        artifact_registrar,
        tracks=[
            ("host1", "Tr1.webm", 1000.0, "host"),
            ("guest1", "Tr2.webm", 999.0, "guest-a"),
            ("guest2", "Tr3.webm", 990.0, "guest-b"),
        ],
        created_at_offsets=[0.0, 1.0, 2.0],
    )

    with pytest.raises(AuphonicError, match="exceeds the 2000 ppm limit"):
        plan_drift_correction(
            config=config,
            runtime_paths=runtime_paths,
            db_file=runtime_paths.db_file,
            session=session,
            filename="Tr3.webm",
            cozytrack_client=cozytrack,
        )


def test_plan_drift_correction_requires_cozytrack_start_times(
    app_config_factory, runtime_factory, session_factory, artifact_registrar, tmp_path
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session = session_factory(
        runtime_paths.db_file,
        session_uid="sd-two",
        status="auphonic_prepared",
        auphonic_production_id="prod-123",
    )
    for role, name, duration in [("host1", "Tr1.webm", 10.0), ("host2", "Tr2.webm", 9.0)]:
        path = tmp_path / name
        path.write_bytes(name.encode())
        artifact_registrar(
            runtime_paths.db_file,
            runtime_paths,
            session_uid=session.session_uid,
            kind="raw_track",
            role=role,
            path=path,
            duration_seconds=duration,
        )

    with pytest.raises(AuphonicError, match="Cozytrack start times"):
        plan_drift_correction(
            config=config,
            runtime_paths=runtime_paths,
            db_file=runtime_paths.db_file,
            session=session,
            filename="Tr2.webm",
        )


# ---- Rendering ----


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe required",
)
def test_render_drift_corrected_track_stretches_to_target_length(tmp_path) -> None:
    source = tmp_path / "tone.wav"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi",
            "-i", "sine=frequency=440:sample_rate=48000:duration=10",
            str(source),
        ],
        check=True,
    )
    destination = tmp_path / "out" / "tone_drift_corrected.flac"

    render_drift_corrected_track(source, destination, stretch_ratio=1.01)

    probe = json.loads(
        subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries",
                "stream=sample_rate,codec_name:format=duration", "-of", "json",
                str(destination),
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    )
    assert probe["streams"][0]["codec_name"] == "flac"
    assert probe["streams"][0]["sample_rate"] == "48000"
    assert float(probe["format"]["duration"]) == pytest.approx(10.1, abs=0.01)


# ---- Applying ----


def test_apply_drift_correction_uploads_attaches_and_sets_offsets(
    app_config_factory,
    runtime_factory,
    session_factory,
    artifact_registrar,
    moto_s3,
    tmp_path,
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path, runtime_paths, session_factory, artifact_registrar
    )
    plan = plan_drift_correction(
        config=config,
        runtime_paths=runtime_paths,
        db_file=runtime_paths.db_file,
        session=session,
        filename="Tr3.webm",
        cozytrack_client=cozytrack,
    )
    corrected = tmp_path / "work" / plan.corrected_filename
    corrected.parent.mkdir()
    corrected.write_bytes(b"stretched audio")
    client = FakeAuphonicClient()

    result = apply_drift_correction(
        config=config,
        runtime_paths=runtime_paths,
        db_file=runtime_paths.db_file,
        session=session,
        plan=plan,
        corrected_path=corrected,
        client=client,
        cozytrack_client=cozytrack,
        duration_probe=lambda path: 4626.517,
    )

    record = get_media_artifact(
        runtime_paths.db_file, session.session_uid, kind="raw_track_corrected", role="guest2"
    )
    assert record is not None
    assert record.filename == "Tr3_drift_corrected.flac"
    assert record.source_id == "ct-track-3"
    assert record.duration_seconds == pytest.approx(4626.517)
    assert get_media_artifact(
        runtime_paths.db_file, session.session_uid, kind="raw_track", role="guest2"
    ).filename == "Tr3.webm"

    assert len(client.attachments) == 1
    production_id, track_id, service_id, key = client.attachments[0]
    assert (production_id, track_id, service_id) == ("prod-123", "Remote 2", "svc-podline")
    assert key.endswith(f"/raw_track_corrected/{record.sha256}/Tr3_drift_corrected.flac")

    assert [(t, o) for _p, t, o in client.offset_updates] == [
        ("Remote 1", pytest.approx(1.292)),
        ("Remote 2", pytest.approx(2.217)),
    ]
    assert result.offset_result.applied is True
    assert [r.filename for r in result.records] == ["Tr3_drift_corrected.flac"]
    assert result.track_ids == ["Remote 2"]

    with connect(runtime_paths.db_file) as connection:
        details = [
            row[0]
            for row in connection.execute(
                "SELECT detail FROM events WHERE session_uid = ?", (session.session_uid,)
            )
        ]
    assert any("drift-corrected Tr3.webm" in detail for detail in details)


def test_apply_drift_correction_rejects_render_of_wrong_length(
    app_config_factory, runtime_factory, session_factory, artifact_registrar, tmp_path
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path, runtime_paths, session_factory, artifact_registrar
    )
    plan = plan_drift_correction(
        config=config,
        runtime_paths=runtime_paths,
        db_file=runtime_paths.db_file,
        session=session,
        filename="Tr3.webm",
        cozytrack_client=cozytrack,
    )
    corrected = tmp_path / plan.corrected_filename
    corrected.write_bytes(b"stretched audio")
    client = FakeAuphonicClient()

    with pytest.raises(AuphonicError, match="expected 4626.522s"):
        apply_drift_correction(
            config=config,
            runtime_paths=runtime_paths,
            db_file=runtime_paths.db_file,
            session=session,
            plan=plan,
            corrected_path=corrected,
            client=client,
            cozytrack_client=cozytrack,
            duration_probe=lambda path: 4624.100,
        )
    assert client.attachments == []
    assert client.offset_updates == []


# ---- Check clips ----


def test_parse_rms_levels_reads_ffmpeg_metadata_output() -> None:
    text = "\n".join(
        [
            "frame:0    pts:0       pts_time:0",
            "lavfi.astats.Overall.RMS_level=-42.5",
            "frame:1    pts:400     pts_time:0.05",
            "lavfi.astats.Overall.RMS_level=-inf",
            "frame:2    pts:800     pts_time:0.1",
            "lavfi.astats.Overall.RMS_level=-12.0",
        ]
    )

    assert parse_rms_levels(text) == [-42.5, -120.0, -12.0]


def test_speech_activity_marks_loud_frames() -> None:
    levels = [-80.0] * 50 + [-20.0] * 30 + [-80.0] * 50

    activity = speech_activity_from_levels(levels)

    assert not any(activity[:40])
    assert all(activity[55:75])
    assert not any(activity[95:])


def test_choose_check_windows_prefers_exchanges_with_target_across_timeline() -> None:
    frames_per_second = 20
    total = 600 * frames_per_second  # 10 minutes
    target = [False] * total
    other = [False] * total

    def talk(track, start_s, end_s):
        for i in range(start_s * frames_per_second, end_s * frames_per_second):
            track[i] = True

    # Rapid back-and-forth around 2:00 and 8:00; target alone around 5:00.
    for t in range(120, 150, 4):
        talk(target, t, t + 2)
        talk(other, t + 2, t + 4)
    for t in range(480, 510, 4):
        talk(other, t, t + 2)
        talk(target, t + 2, t + 4)
    talk(target, 300, 330)

    windows = choose_check_windows(
        target_activity=target,
        other_activity=[other],
        frames_per_second=frames_per_second,
        window_seconds=30,
        bins=2,
    )

    assert len(windows) == 2
    assert 110 <= windows[0] <= 130
    assert 470 <= windows[1] <= 490


# ---- Review follow-ups ----


def test_offset_check_rejects_start_time_at_reference_end(
    app_config_factory, runtime_factory, session_factory, artifact_registrar, tmp_path
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path,
        runtime_paths,
        session_factory,
        artifact_registrar,
        tracks=[
            ("host1", "Tr1.webm", 10.0, "host"),
            ("guest1", "Tr2.webm", 9.9, "guest-a"),
            ("guest2", "Tr3.webm", 9.0, "guest-b"),
        ],
        created_at_offsets=[0.0, 0.1, 10.0],
    )

    with pytest.raises(AuphonicError, match="inconsistent with the audio"):
        plan_session_auphonic_offset(
            config=config,
            runtime_paths=runtime_paths,
            db_file=runtime_paths.db_file,
            session=session,
            client=FakeAuphonicClient(),
            cozytrack_client=cozytrack,
        )


def test_stretch_filter_keeps_long_takes_within_tolerance() -> None:
    # 48000 / ratio = 47999.5 Hz: the worst case for whole-number rounding at
    # the source rate (~10 ppm, ~75 ms over two hours).
    ratio = 48000 / 47999.5
    audio_filter, achieved = stretch_filter(48000, ratio)

    two_hours = 7200.0
    assert abs(two_hours * achieved - two_hours * ratio) < 0.02
    assert "asetrate=" in audio_filter
    relabelled = audio_filter.split("asetrate=")[1].split(",")[0]
    assert relabelled.isdigit()


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe required",
)
def test_render_hits_fractional_target_rate_precisely(tmp_path) -> None:
    source = tmp_path / "tone.wav"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi",
            "-i", "sine=frequency=440:sample_rate=48000:duration=300",
            str(source),
        ],
        check=True,
    )
    ratio = 48000 / 47999.5  # rounding at 48 kHz would be ~3.1 ms off here
    destination = tmp_path / "tone_drift_corrected.flac"

    render_drift_corrected_track(source, destination, stretch_ratio=ratio)

    samples = int(
        json.loads(
            subprocess.run(
                [
                    "ffprobe", "-v", "error", "-show_entries", "stream=duration_ts",
                    "-of", "json", str(destination),
                ],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        )["streams"][0]["duration_ts"]
    )
    assert abs(samples / 48000 - 300 * ratio) < 0.001


class AttachFailsOnceClient(FakeAuphonicClient):
    def __init__(self, *, repoint_before_failing: bool) -> None:
        super().__init__()
        self.repoint_before_failing = repoint_before_failing
        self.failed = False

    def attach_service_input(self, production_id, track_id, service_id, input_key):
        if not self.failed:
            self.failed = True
            if self.repoint_before_failing:
                super().attach_service_input(production_id, track_id, service_id, input_key)
            raise AuphonicError("Auphonic attach failed")
        return super().attach_service_input(production_id, track_id, service_id, input_key)


@pytest.mark.parametrize("repoint_before_failing", [False, True])
def test_failed_attach_leaves_raw_track_active_and_retry_succeeds(
    app_config_factory,
    runtime_factory,
    session_factory,
    artifact_registrar,
    moto_s3,
    tmp_path,
    repoint_before_failing,
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path, runtime_paths, session_factory, artifact_registrar
    )
    client = AttachFailsOnceClient(repoint_before_failing=repoint_before_failing)

    def run():
        plan = plan_drift_correction(
            config=config,
            runtime_paths=runtime_paths,
            db_file=runtime_paths.db_file,
            session=session,
            filename="Tr3.webm",
            cozytrack_client=cozytrack,
        )
        corrected = tmp_path / "work" / plan.corrected_filename
        corrected.parent.mkdir(exist_ok=True)
        corrected.write_bytes(b"stretched audio")
        return apply_drift_correction(
            config=config,
            runtime_paths=runtime_paths,
            db_file=runtime_paths.db_file,
            session=session,
            plan=plan,
            corrected_path=corrected,
            client=client,
            cozytrack_client=cozytrack,
            duration_probe=lambda path: 4626.522,
        )

    with pytest.raises(AuphonicError, match="attach failed"):
        run()
    assert get_media_artifact(
        runtime_paths.db_file, session.session_uid, kind="raw_track_corrected", role="guest2"
    ) is None
    assert client.offset_updates == []

    result = run()

    assert [r.filename for r in result.records] == ["Tr3_drift_corrected.flac"]
    assert [(t, o) for _p, t, o in client.offset_updates] == [
        ("Remote 1", pytest.approx(1.292)),
        ("Remote 2", pytest.approx(2.212)),
    ]


TWO_DRIFTING_TRACKS = [
    ("host1", "Tr1.webm", 4628.734, "host"),
    ("guest1", "Tr2.webm", 4626.000, "guest-a"),
    ("guest2", "Tr3.webm", 4624.100, "guest-b"),
]


def _two_drifting_plans(config, runtime_paths, session, cozytrack, filenames):
    return [
        plan_drift_correction(
            config=config,
            runtime_paths=runtime_paths,
            db_file=runtime_paths.db_file,
            session=session,
            filename=name,
            cozytrack_client=cozytrack,
        )
        for name in filenames
    ]


def test_correcting_one_of_two_drifting_tracks_changes_nothing(
    app_config_factory,
    runtime_factory,
    session_factory,
    artifact_registrar,
    moto_s3,
    tmp_path,
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path, runtime_paths, session_factory, artifact_registrar,
        tracks=TWO_DRIFTING_TRACKS,
    )
    [plan] = _two_drifting_plans(config, runtime_paths, session, cozytrack, ["Tr3.webm"])
    corrected = tmp_path / plan.corrected_filename
    corrected.write_bytes(b"stretched audio")
    client = FakeAuphonicClient()

    with pytest.raises(
        AuphonicError,
        match=r"Tr2\.webm also disagree.*--correct-drift Tr2\.webm --correct-drift Tr3\.webm --apply",
    ):
        apply_drift_correction(
            config=config,
            runtime_paths=runtime_paths,
            db_file=runtime_paths.db_file,
            session=session,
            plan=plan,
            corrected_path=corrected,
            client=client,
            cozytrack_client=cozytrack,
            duration_probe=lambda path: plan.target_duration_seconds,
        )

    assert client.attachments == []
    assert client.offset_updates == []
    assert get_media_artifact(
        runtime_paths.db_file, session.session_uid, kind="raw_track_corrected", role="guest2"
    ) is None


def test_correcting_both_drifting_tracks_together_applies_offsets(
    app_config_factory,
    runtime_factory,
    session_factory,
    artifact_registrar,
    moto_s3,
    tmp_path,
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path, runtime_paths, session_factory, artifact_registrar,
        tracks=TWO_DRIFTING_TRACKS,
    )
    plans = _two_drifting_plans(
        config, runtime_paths, session, cozytrack, ["Tr2.webm", "Tr3.webm"]
    )
    corrections = []
    targets = {}
    for plan in plans:
        path = tmp_path / plan.corrected_filename
        path.write_bytes(plan.corrected_filename.encode())
        corrections.append((plan, path))
        targets[path.name] = plan.target_duration_seconds
    client = FakeAuphonicClient()

    result = apply_drift_corrections(
        config=config,
        runtime_paths=runtime_paths,
        db_file=runtime_paths.db_file,
        session=session,
        corrections=corrections,
        client=client,
        cozytrack_client=cozytrack,
        duration_probe=lambda path: targets[path.name],
    )

    assert sorted(t for _p, t, _s, _k in client.attachments) == ["Remote 1", "Remote 2"]
    assert [(t, o) for _p, t, o in client.offset_updates] == [
        ("Remote 1", pytest.approx(1.084)),
        ("Remote 2", pytest.approx(2.212)),
    ]
    assert sorted(r.role for r in result.records) == ["guest1", "guest2"]


# ---- Second review follow-ups ----


def test_cached_render_is_redone_when_source_audio_changes(
    app_config_factory, runtime_factory, session_factory, artifact_registrar, tmp_path, monkeypatch
) -> None:
    import podline.drift_correction as drift_module
    from podline.drift_correction import ensure_corrected_track

    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path, runtime_paths, session_factory, artifact_registrar
    )
    renders = []

    def fake_render(source, destination, *, stretch_ratio):
        renders.append(Path(source).read_bytes())
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"render of " + Path(source).read_bytes())

    monkeypatch.setattr(drift_module, "render_drift_corrected_track", fake_render)

    def plan_and_ensure():
        plan = plan_drift_correction(
            config=config,
            runtime_paths=runtime_paths,
            db_file=runtime_paths.db_file,
            session=session,
            filename="Tr3.webm",
            cozytrack_client=cozytrack,
        )
        return ensure_corrected_track(
            config=config,
            runtime_paths=runtime_paths,
            plan=plan,
            out_dir=tmp_path / "check",
            duration_probe=lambda path: 4626.522,
        )

    plan_and_ensure()
    plan_and_ensure()
    assert renders == [b"track-3"]  # second call reused the render

    replacement = tmp_path / "replacement" / "Tr3.webm"
    replacement.parent.mkdir()
    replacement.write_bytes(b"different audio, same length")
    artifact_registrar(
        runtime_paths.db_file,
        runtime_paths,
        session_uid=session.session_uid,
        kind="raw_track",
        role="guest2",
        path=replacement,
        duration_seconds=4624.100,
        source_provider="cozytrack",
        source_id="ct-track-3",
    )

    path = plan_and_ensure()

    assert renders == [b"track-3", b"different audio, same length"]
    assert path.read_bytes() == b"render of different audio, same length"


def test_interrupted_multi_track_registration_changes_nothing_and_retries(
    app_config_factory,
    runtime_factory,
    session_factory,
    artifact_registrar,
    moto_s3,
    tmp_path,
    monkeypatch,
) -> None:
    import podline.repository as repository_module

    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path, runtime_paths, session_factory, artifact_registrar,
        tracks=TWO_DRIFTING_TRACKS,
    )
    client = FakeAuphonicClient()

    def run():
        plans = _two_drifting_plans(
            config, runtime_paths, session, cozytrack, ["Tr2.webm", "Tr3.webm"]
        )
        corrections = []
        targets = {}
        for plan in plans:
            path = tmp_path / plan.corrected_filename
            path.write_bytes(plan.corrected_filename.encode())
            corrections.append((plan, path))
            targets[path.name] = plan.target_duration_seconds
        return apply_drift_corrections(
            config=config,
            runtime_paths=runtime_paths,
            db_file=runtime_paths.db_file,
            session=session,
            corrections=corrections,
            client=client,
            cozytrack_client=cozytrack,
            duration_probe=lambda path: targets[path.name],
        )

    real_insert = repository_module._insert_media_artifact
    calls = {"count": 0}

    def insert_fails_on_second(connection, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            raise RuntimeError("process stopped mid-registration")
        return real_insert(connection, **kwargs)

    monkeypatch.setattr(repository_module, "_insert_media_artifact", insert_fails_on_second)
    with pytest.raises(RuntimeError, match="mid-registration"):
        run()
    for role in ("guest1", "guest2"):
        assert get_media_artifact(
            runtime_paths.db_file, session.session_uid, kind="raw_track_corrected", role=role
        ) is None
    with connect(runtime_paths.db_file) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM events WHERE detail LIKE 'drift-corrected%'"
        ).fetchone()[0] == 0
    assert client.offset_updates == []

    monkeypatch.setattr(repository_module, "_insert_media_artifact", real_insert)
    result = run()

    assert sorted(r.role for r in result.records) == ["guest1", "guest2"]
    assert [(t, o) for _p, t, o in client.offset_updates] == [
        ("Remote 1", pytest.approx(1.084)),
        ("Remote 2", pytest.approx(2.212)),
    ]


def test_plan_drift_correction_works_for_two_track_session(
    app_config_factory, runtime_factory, session_factory, artifact_registrar, tmp_path
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path,
        runtime_paths,
        session_factory,
        artifact_registrar,
        tracks=[
            ("host1", "Tr1.webm", 1000.0, "host"),
            ("guest1", "Tr2.webm", 998.0, "guest-a"),
        ],
        created_at_offsets=[0.0, 1.0],
    )

    plan = plan_drift_correction(
        config=config,
        runtime_paths=runtime_paths,
        db_file=runtime_paths.db_file,
        session=session,
        filename="Tr2.webm",
        cozytrack_client=cozytrack,
    )

    assert plan.target_duration_seconds == pytest.approx(999.0)
    assert plan.stretch_ratio == pytest.approx(999.0 / 998.0)


def test_plan_drift_correction_works_when_track_lengths_are_equal(
    app_config_factory, runtime_factory, session_factory, artifact_registrar, tmp_path
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path,
        runtime_paths,
        session_factory,
        artifact_registrar,
        tracks=[
            ("host1", "Tr1.webm", 1000.0, "host"),
            ("guest1", "Tr2.webm", 1000.0, "guest-a"),
            ("guest2", "Tr3.webm", 1000.0, "guest-b"),
        ],
        created_at_offsets=[0.0, 0.0, 1.0],
    )

    plan = plan_drift_correction(
        config=config,
        runtime_paths=runtime_paths,
        db_file=runtime_paths.db_file,
        session=session,
        filename="Tr3.webm",
        cozytrack_client=cozytrack,
    )

    assert plan.diagnosis.lost_seconds == pytest.approx(-1.0)  # gained a second
    assert plan.target_duration_seconds == pytest.approx(999.0)
    assert plan.stretch_ratio == pytest.approx(0.999)


# ---- Third review follow-ups ----


def test_offset_plan_resets_stale_offsets_on_zero_offset_tracks(
    app_config_factory, runtime_factory, session_factory, artifact_registrar, tmp_path
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path,
        runtime_paths,
        session_factory,
        artifact_registrar,
        tracks=[
            ("host1", "Tr1.webm", 1000.0, "host"),
            ("guest1", "Tr2.webm", 1000.0, "guest-a"),
            ("guest2", "Tr3.webm", 999.0, "guest-b"),
        ],
        created_at_offsets=[0.0, 0.0, 1.0],
    )
    client = FakeAuphonicClient()
    client.tracks[0]["offset"] = 1.5  # e.g. it was a late track before a correction
    client.tracks[1]["offset"] = 0.7

    plan = plan_session_auphonic_offset(
        config=config,
        runtime_paths=runtime_paths,
        db_file=runtime_paths.db_file,
        session=session,
        client=client,
        cozytrack_client=cozytrack,
    )

    assert [(t.track_id, t.offset_seconds) for t in plan.targets] == [
        ("Host", 0.0),
        ("Remote 1", 0.0),
        ("Remote 2", pytest.approx(1.0)),
    ]
    assert plan.aligned_assets == []


def test_apply_refuses_when_measured_render_would_break_final_plan(
    app_config_factory,
    runtime_factory,
    session_factory,
    artifact_registrar,
    moto_s3,
    tmp_path,
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path,
        runtime_paths,
        session_factory,
        artifact_registrar,
        tracks=[
            ("host1", "Tr1.webm", 1000.000, "host"),
            ("guest1", "Tr2.webm", 998.510, "guest-a"),  # 0.490 s off: just inside
            ("guest2", "Tr3.webm", 998.500, "guest-b"),
        ],
        created_at_offsets=[0.0, 1.0, 0.010],
    )
    plan = plan_drift_correction(
        config=config,
        runtime_paths=runtime_paths,
        db_file=runtime_paths.db_file,
        session=session,
        filename="Tr3.webm",
        cozytrack_client=cozytrack,
    )
    assert plan.target_duration_seconds == pytest.approx(999.990)
    corrected = tmp_path / plan.corrected_filename
    corrected.write_bytes(b"stretched audio")
    client = FakeAuphonicClient()

    # 1000.020 s passes the ±0.05 s render check but becomes the new reference,
    # which pushes Tr2 to 0.520 s off.
    with pytest.raises(AuphonicError, match=r"would still be outside.*Tr2\.webm off by \+0\.520s"):
        apply_drift_correction(
            config=config,
            runtime_paths=runtime_paths,
            db_file=runtime_paths.db_file,
            session=session,
            plan=plan,
            corrected_path=corrected,
            client=client,
            cozytrack_client=cozytrack,
            duration_probe=lambda path: 1000.020,
        )
    assert client.attachments == []
    assert client.offset_updates == []
    assert get_media_artifact(
        runtime_paths.db_file, session.session_uid, kind="raw_track_corrected", role="guest2"
    ) is None


def test_choose_check_windows_uses_eligible_runner_up_in_a_bin() -> None:
    frames_per_second = 20
    total = 600 * frames_per_second
    target = [False] * total
    other = [False] * total

    def talk(track, start_s, end_s):
        for i in range(start_s * frames_per_second, end_s * frames_per_second):
            track[i] = True

    for t in range(10, 40, 2):  # busiest exchange, but before the earliest start
        talk(target, t, t + 1)
        talk(other, t + 1, t + 2)
    for t in range(200, 230, 6):  # weaker exchange, eligible
        talk(target, t, t + 3)
        talk(other, t + 3, t + 6)

    windows = choose_check_windows(
        target_activity=target,
        other_activity=[other],
        frames_per_second=frames_per_second,
        window_seconds=30,
        bins=1,
        earliest_start_seconds=60,
        latest_start_seconds=570,
    )

    assert len(windows) == 1
    assert 180 <= windows[0] <= 210


# ---- Fourth review follow-ups ----


def _register_corrected_tr3(runtime_paths, artifact_registrar, session, tmp_path):
    corrected = tmp_path / "Tr3_drift_corrected.flac"
    corrected.write_bytes(b"corrected")
    artifact_registrar(
        runtime_paths.db_file,
        runtime_paths,
        session_uid=session.session_uid,
        kind="raw_track_corrected",
        role="guest2",
        path=corrected,
        duration_seconds=4626.522,
        source_provider="cozytrack",
        source_id="ct-track-3",
    )


def _roles_by_filename(config, runtime_paths, session):
    from podline.auphonic import _spoken_raw_tracks

    return {
        artifact.filename: artifact.role
        for artifact in _spoken_raw_tracks(config, runtime_paths.db_file, session.session_uid)
    }


def test_role_swap_on_reingest_keeps_correction_with_its_speaker(
    app_config_factory, runtime_factory, session_factory, artifact_registrar, tmp_path
) -> None:
    from podline.repository import reconcile_artifact_roles

    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, _cozytrack = _episode_session(
        tmp_path, runtime_paths, session_factory, artifact_registrar
    )
    _register_corrected_tr3(runtime_paths, artifact_registrar, session, tmp_path)

    reconcile_artifact_roles(
        runtime_paths.db_file,
        session_uid=session.session_uid,
        status="auphonic_prepared",
        role_updates={"guest1": "guest2", "guest2": "guest1"},
        timestamp="later",
        detail="re-ingest swapped guest roles",
    )

    assert _roles_by_filename(config, runtime_paths, session) == {
        "Tr1.webm": "host1",
        "Tr3_drift_corrected.flac": "guest1",
        "Tr2.webm": "guest2",
    }
    corrected = get_media_artifact(
        runtime_paths.db_file, session.session_uid, kind="raw_track_corrected", role="guest1"
    )
    assert corrected is not None and corrected.source_id == "ct-track-3"


def test_correction_pairs_by_source_id_even_if_roles_diverged(
    app_config_factory, runtime_factory, session_factory, artifact_registrar, tmp_path
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, _cozytrack = _episode_session(
        tmp_path, runtime_paths, session_factory, artifact_registrar
    )
    _register_corrected_tr3(runtime_paths, artifact_registrar, session, tmp_path)
    # Raw roles swapped by an older re-ingest that did not know about corrections.
    with connect(runtime_paths.db_file) as connection:
        for old, new in (("guest1", "tmp"), ("guest2", "guest1"), ("tmp", "guest2")):
            connection.execute(
                "UPDATE media_artifacts SET role = ? WHERE session_uid = ? AND kind = 'raw_track' AND role = ?",
                (new, session.session_uid, old),
            )
        connection.commit()

    assert _roles_by_filename(config, runtime_paths, session) == {
        "Tr1.webm": "host1",
        "Tr3_drift_corrected.flac": "guest1",
        "Tr2.webm": "guest2",
    }


def test_apply_checks_every_offset_slot_before_changing_anything(
    app_config_factory,
    runtime_factory,
    session_factory,
    artifact_registrar,
    moto_s3,
    tmp_path,
) -> None:
    import boto3

    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path, runtime_paths, session_factory, artifact_registrar
    )
    plan = plan_drift_correction(
        config=config,
        runtime_paths=runtime_paths,
        db_file=runtime_paths.db_file,
        session=session,
        filename="Tr3.webm",
        cozytrack_client=cozytrack,
    )
    corrected = tmp_path / plan.corrected_filename
    corrected.write_bytes(b"stretched audio")
    client = FakeAuphonicClient()
    client.tracks[1]["input_file"] = "sessions/x/raw_track/b/Renamed.webm"  # Tr2's slot gone

    with pytest.raises(AuphonicError, match="Could not match Auphonic track for Tr2.webm"):
        apply_drift_correction(
            config=config,
            runtime_paths=runtime_paths,
            db_file=runtime_paths.db_file,
            session=session,
            plan=plan,
            corrected_path=corrected,
            client=client,
            cozytrack_client=cozytrack,
            duration_probe=lambda path: 4626.522,
        )

    assert client.attachments == []
    assert client.offset_updates == []
    assert get_media_artifact(
        runtime_paths.db_file, session.session_uid, kind="raw_track_corrected", role="guest2"
    ) is None
    listing = boto3.client("s3", region_name="us-east-1").list_objects_v2(
        Bucket=config.storage.bucket, Prefix=f"sessions/{session.session_uid}/raw_track_corrected/"
    )
    assert listing.get("KeyCount", 0) == 0


def test_cached_render_is_redone_when_render_file_is_replaced(
    app_config_factory, runtime_factory, session_factory, artifact_registrar, tmp_path, monkeypatch
) -> None:
    import podline.drift_correction as drift_module
    from podline.drift_correction import ensure_corrected_track

    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path, runtime_paths, session_factory, artifact_registrar
    )
    renders = []

    def fake_render(source, destination, *, stretch_ratio):
        renders.append(1)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"genuine render")

    monkeypatch.setattr(drift_module, "render_drift_corrected_track", fake_render)
    plan = plan_drift_correction(
        config=config,
        runtime_paths=runtime_paths,
        db_file=runtime_paths.db_file,
        session=session,
        filename="Tr3.webm",
        cozytrack_client=cozytrack,
    )

    def ensure():
        return ensure_corrected_track(
            config=config,
            runtime_paths=runtime_paths,
            plan=plan,
            out_dir=tmp_path / "check",
            duration_probe=lambda path: 4626.522,  # same length either way
        )

    path = ensure()
    path.write_bytes(b"someone else's audio, same length")

    path = ensure()

    assert len(renders) == 2
    assert path.read_bytes() == b"genuine render"


# ---- Fifth review follow-up ----


class AttachIgnoredClient(FakeAuphonicClient):
    """Accepts the attach request but keeps listing the raw input."""

    def attach_service_input(self, production_id, track_id, service_id, input_key):
        self.attachments.append((production_id, track_id, service_id, input_key))
        return {"status_code": 200, "data": {}}


def test_apply_verifies_auphonic_stored_the_corrected_input(
    app_config_factory,
    runtime_factory,
    session_factory,
    artifact_registrar,
    moto_s3,
    tmp_path,
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path, runtime_paths, session_factory, artifact_registrar
    )
    plan = plan_drift_correction(
        config=config,
        runtime_paths=runtime_paths,
        db_file=runtime_paths.db_file,
        session=session,
        filename="Tr3.webm",
        cozytrack_client=cozytrack,
    )
    corrected = tmp_path / plan.corrected_filename
    corrected.write_bytes(b"stretched audio")
    client = AttachIgnoredClient()

    with pytest.raises(AuphonicError, match="Remote 2 still lists Tr3.webm"):
        apply_drift_correction(
            config=config,
            runtime_paths=runtime_paths,
            db_file=runtime_paths.db_file,
            session=session,
            plan=plan,
            corrected_path=corrected,
            client=client,
            cozytrack_client=cozytrack,
            duration_probe=lambda path: 4626.522,
        )

    assert len(client.attachments) == 1
    assert client.offset_updates == []
    assert get_media_artifact(
        runtime_paths.db_file, session.session_uid, kind="raw_track_corrected", role="guest2"
    ) is None


class AttachKeepsEarlierRenderClient(FakeAuphonicClient):
    """Keeps an earlier render with the same filename but another hash."""

    def attach_service_input(self, production_id, track_id, service_id, input_key):
        self.attachments.append((production_id, track_id, service_id, input_key))
        for track in self.tracks:
            if track["id"] == track_id:
                track["input_file"] = (
                    "sessions/sd-drift/raw_track_corrected/earlierhash/Tr3_drift_corrected.flac"
                )
        return {"status_code": 200, "data": {}}


def test_apply_rejects_same_filename_with_different_content_hash(
    app_config_factory,
    runtime_factory,
    session_factory,
    artifact_registrar,
    moto_s3,
    tmp_path,
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path, runtime_paths, session_factory, artifact_registrar
    )
    plan = plan_drift_correction(
        config=config,
        runtime_paths=runtime_paths,
        db_file=runtime_paths.db_file,
        session=session,
        filename="Tr3.webm",
        cozytrack_client=cozytrack,
    )
    corrected = tmp_path / plan.corrected_filename
    corrected.write_bytes(b"new render")
    client = AttachKeepsEarlierRenderClient()

    with pytest.raises(AuphonicError, match="earlierhash"):
        apply_drift_correction(
            config=config,
            runtime_paths=runtime_paths,
            db_file=runtime_paths.db_file,
            session=session,
            plan=plan,
            corrected_path=corrected,
            client=client,
            cozytrack_client=cozytrack,
            duration_probe=lambda path: 4626.522,
        )
    assert get_media_artifact(
        runtime_paths.db_file, session.session_uid, kind="raw_track_corrected", role="guest2"
    ) is None


def test_attach_readback_error_redacts_signed_urls(
    app_config_factory,
    runtime_factory,
    session_factory,
    artifact_registrar,
    moto_s3,
    tmp_path,
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path, runtime_paths, session_factory, artifact_registrar
    )
    plan = plan_drift_correction(
        config=config,
        runtime_paths=runtime_paths,
        db_file=runtime_paths.db_file,
        session=session,
        filename="Tr3.webm",
        cozytrack_client=cozytrack,
    )
    corrected = tmp_path / plan.corrected_filename
    corrected.write_bytes(b"stretched audio")
    client = AttachIgnoredClient()
    client.tracks[2]["input_file"] = (
        "https://bucket.s3.amazonaws.com/Tr3.webm?X-Amz-Signature=secret123&X-Amz-Credential=key456"
    )

    with pytest.raises(AuphonicError) as excinfo:
        apply_drift_correction(
            config=config,
            runtime_paths=runtime_paths,
            db_file=runtime_paths.db_file,
            session=session,
            plan=plan,
            corrected_path=corrected,
            client=client,
            cozytrack_client=cozytrack,
            duration_probe=lambda path: 4626.522,
        )

    message = str(excinfo.value)
    assert "still lists Tr3.webm" in message
    assert "secret123" not in message and "key456" not in message


# ---- Eighth review follow-up ----


def test_plan_refuses_when_reference_likely_gained_time(
    app_config_factory, runtime_factory, session_factory, artifact_registrar, tmp_path
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path,
        runtime_paths,
        session_factory,
        artifact_registrar,
        tracks=[
            ("host1", "Tr1.webm", 3600.0, "host"),       # healthy, started first
            ("guest1", "Tr2.webm", 3600.8, "guest-a"),   # started 0.3 s later, gained 1.1 s
        ],
        created_at_offsets=[0.0, 0.3],
    )

    with pytest.raises(AuphonicError, match=r"started 0\.300s before the reference Tr2\.webm.*gained time"):
        plan_drift_correction(
            config=config,
            runtime_paths=runtime_paths,
            db_file=runtime_paths.db_file,
            session=session,
            filename="Tr1.webm",
            cozytrack_client=cozytrack,
        )


# ---- Follow-up: a slow track that started first; readback formats ----

# Tr3 (Safari, slow clock) started first and lost 2.4 s, so Tr1, which started
# 1 s later, is the longest. Tr2 agrees with Tr1, so Tr1 is healthy.
SLOW_TRACK_STARTED_FIRST = [
    ("host1", "Tr1.webm", 4627.734, "host"),
    ("guest1", "Tr2.webm", 4626.734, "guest-a"),
    ("guest2", "Tr3.webm", 4626.334, "guest-b"),
]
SLOW_TRACK_STARTED_FIRST_CREATED_AT = [1.0, 2.0, 0.0]


def test_plan_corrects_slow_track_that_started_first_when_others_agree(
    app_config_factory, runtime_factory, session_factory, artifact_registrar, tmp_path
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path,
        runtime_paths,
        session_factory,
        artifact_registrar,
        tracks=SLOW_TRACK_STARTED_FIRST,
        created_at_offsets=SLOW_TRACK_STARTED_FIRST_CREATED_AT,
    )

    plan = plan_drift_correction(
        config=config,
        runtime_paths=runtime_paths,
        db_file=runtime_paths.db_file,
        session=session,
        filename="Tr3.webm",
        cozytrack_client=cozytrack,
    )

    assert plan.reference.asset.filename == "Tr1.webm"
    assert plan.start_offset_seconds == pytest.approx(-1.0)
    assert plan.target_duration_seconds == pytest.approx(4628.734)
    assert plan.diagnosis.lost_seconds == pytest.approx(2.4)


def test_apply_makes_corrected_early_track_the_reference(
    app_config_factory,
    runtime_factory,
    session_factory,
    artifact_registrar,
    moto_s3,
    tmp_path,
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path,
        runtime_paths,
        session_factory,
        artifact_registrar,
        tracks=SLOW_TRACK_STARTED_FIRST,
        created_at_offsets=SLOW_TRACK_STARTED_FIRST_CREATED_AT,
    )
    plan = plan_drift_correction(
        config=config,
        runtime_paths=runtime_paths,
        db_file=runtime_paths.db_file,
        session=session,
        filename="Tr3.webm",
        cozytrack_client=cozytrack,
    )
    corrected = tmp_path / "work" / plan.corrected_filename
    corrected.parent.mkdir()
    corrected.write_bytes(b"stretched audio")
    client = FakeAuphonicClient()

    result = apply_drift_correction(
        config=config,
        runtime_paths=runtime_paths,
        db_file=runtime_paths.db_file,
        session=session,
        plan=plan,
        corrected_path=corrected,
        client=client,
        cozytrack_client=cozytrack,
        duration_probe=lambda path: 4628.734,
    )

    assert result.offset_result.plan.reference_asset.filename == "Tr3_drift_corrected.flac"
    assert [(t, o) for _p, t, o in client.offset_updates] == [
        ("Host", pytest.approx(1.0)),
        ("Remote 1", pytest.approx(2.0)),
    ]


def test_plan_refuses_early_track_when_no_other_track_backs_the_reference(
    app_config_factory, runtime_factory, session_factory, artifact_registrar, tmp_path
) -> None:
    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path,
        runtime_paths,
        session_factory,
        artifact_registrar,
        tracks=[
            ("host1", "Tr1.webm", 3600.0, "host"),       # healthy, started first
            ("guest1", "Tr2.webm", 3600.8, "guest-a"),   # started 0.3 s later, gained 1.1 s
            ("guest2", "Tr3.webm", 3599.5, "guest-b"),   # healthy, started 0.5 s in
        ],
        created_at_offsets=[0.0, 0.3, 0.5],
    )

    with pytest.raises(AuphonicError, match=r"before the reference Tr2\.webm.*gained time"):
        plan_drift_correction(
            config=config,
            runtime_paths=runtime_paths,
            db_file=runtime_paths.db_file,
            session=session,
            filename="Tr1.webm",
            cozytrack_client=cozytrack,
        )


KEY = "sessions/sd-drift/raw_track_corrected/abc123/Tr3_drift_corrected.flac"


@pytest.mark.parametrize(
    "stored",
    [
        KEY,
        "/" + KEY,
        "podline-media/" + KEY,
        "https://bucket.s3.amazonaws.com/" + KEY + "?X-Amz-Signature=s",
        "https://s3.example/bucket/sessions/sd-drift/raw_track_corrected/abc123/Tr3_drift_corrected.flac",
        "Tr3_drift_corrected.flac",
    ],
)
def test_stored_input_matches_key_in_the_forms_auphonic_may_return(stored) -> None:
    assert stored_input_matches_key(stored, KEY)


@pytest.mark.parametrize(
    "stored",
    [
        "",
        "sessions/sd-drift/raw_track/c/Tr3.webm",
        "sessions/sd-drift/raw_track_corrected/earlierhash/Tr3_drift_corrected.flac",
        "https://bucket.s3.amazonaws.com/sessions/sd-drift/raw_track_corrected/"
        "earlierhash/Tr3_drift_corrected.flac?X-Amz-Signature=s",
        "Tr3.webm",
    ],
)
def test_stored_input_rejects_other_files(stored) -> None:
    assert not stored_input_matches_key(stored, KEY)


def test_multi_track_preview_uses_every_correction_in_after_clips(
    app_config_factory, runtime_factory, session_factory, artifact_registrar, tmp_path, monkeypatch
) -> None:
    import podline.drift_correction as drift_module

    config = app_config_factory(tmp_path)
    runtime_paths = runtime_factory(config)
    session, cozytrack = _episode_session(
        tmp_path, runtime_paths, session_factory, artifact_registrar,
        tracks=TWO_DRIFTING_TRACKS,
    )
    plans = _two_drifting_plans(
        config, runtime_paths, session, cozytrack, ["Tr2.webm", "Tr3.webm"]
    )
    corrected = {}
    for plan in plans:
        path = tmp_path / "check" / plan.corrected_filename
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"corrected")
        corrected[plan.diagnosis.asset.role] = path
    monkeypatch.setattr(
        drift_module, "ensure_corrected_track",
        lambda *, plan, **kwargs: corrected[plan.diagnosis.asset.role],
    )
    monkeypatch.setattr(drift_module, "measure_speech_levels", lambda path: [])
    monkeypatch.setattr(drift_module, "choose_check_windows", lambda **kwargs: [4500.0])
    mixes = {}

    def record_mix(destination, *, start, target, reference, others):
        mixes[destination.name] = [
            (path.name, offset) for path, offset in [target, reference, *others]
        ]

    monkeypatch.setattr(drift_module, "_render_check_clip", record_mix)

    drift_module.preview_drift_correction(
        config=config,
        runtime_paths=runtime_paths,
        plan=plans[1],
        out_dir=tmp_path / "check",
        corrected_tracks=corrected,
        duration_probe=lambda path: plans[1].target_duration_seconds,
    )

    # Both guests are uncorrected before, and both corrected after.
    assert mixes["75m00s_before.mp3"] == [
        ("Tr3.webm", pytest.approx(2.212)),
        ("Tr1.webm", 0.0),
        ("Tr2.webm", pytest.approx(1.084)),
    ]
    assert mixes["75m00s_after.mp3"] == [
        ("Tr3_drift_corrected.flac", pytest.approx(2.212)),
        ("Tr1.webm", 0.0),
        ("Tr2_drift_corrected.flac", pytest.approx(1.084)),
    ]
