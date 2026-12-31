"""Correct a track whose recorder clock drifted, and help check it by ear.

Cozytrack stops every recorder together, so a track that started N seconds
after the reference should be exactly N seconds shorter. When a track is
shorter (or longer) than that, the offset check flags it. This module turns
the manual fix verified on session sd-ddc7865b into a supported path:

1. ``plan_drift_correction`` works out how much to stretch the track so it
   runs from its Cozytrack start time to the common stop.
2. ``preview_drift_correction`` renders the stretched copy plus before/after
   listening clips locally. Nothing is uploaded.
3. ``apply_drift_correction`` uploads the stretched copy as a separate
   ``raw_track_corrected`` artifact (the raw track is kept), points the
   track's Auphonic slot at it, and applies offsets as usual.

The stretch is a uniform resample. It is right when the time was lost evenly
(clock drift). It is wrong for a single jump or a late stop, which is why the
correction is never automatic and comes with listening clips.
"""

from dataclasses import dataclass, replace as dataclass_replace
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlparse

from podline.artifacts import materialize_artifact_record
from podline.auphonic import (
    AuphonicAssetDuration,
    AuphonicClient,
    AuphonicClientProtocol,
    AuphonicError,
    AuphonicOffsetResult,
    DurationProbe,
    TrackDriftDiagnosis,
    _OFFSET_CREATED_AT_TOLERANCE_SECONDS,
    _find_multi_input_track_by_id,
    _find_multi_input_track_for_asset,
    _input_file_basename,
    _validate_offset_production_state,
    diagnose_offset_timing,
    inspect_production,
    load_offset_timing,
    offset_session_auphonic_production,
    probe_audio_duration_from_packets,
    resolve_auphonic_service_id,
)
from podline.config import AppConfig
from podline.cozytrack.client import CozytrackClientProtocol
from podline.models import (
    ArtifactKind,
    MediaArtifactRecord,
    RuntimePaths,
    SessionRecord,
)
from podline.repository import register_media_artifacts_with_events
from podline.storage import MediaStorage, StorageError, redact_url, sha256_of_file

# Real clock drift is a few hundred ppm at most (the Safari case was ~524 ppm).
# Anything far larger is a different failure that a stretch would only hide.
MAX_DRIFT_PPM = 2000.0
# How far the rendered file's length may be from the planned length.
CORRECTED_DURATION_TOLERANCE_SECONDS = 0.05

FRAMES_PER_SECOND = 20  # speech-activity resolution (50 ms frames)
CHECK_CLIP_SECONDS = 30
CHECK_CLIP_BINS = 8


@dataclass(frozen=True)
class DriftCorrectionPlan:
    session_uid: str
    production_id: str
    diagnosis: TrackDriftDiagnosis
    reference: AuphonicAssetDuration
    # Every other track's diagnosis, used to place them in check clips.
    other_diagnoses: List[TrackDriftDiagnosis]

    @property
    def start_offset_seconds(self) -> float:
        return self.diagnosis.created_at_offset_seconds

    @property
    def target_duration_seconds(self) -> float:
        return self.diagnosis.expected_duration_seconds

    @property
    def stretch_ratio(self) -> float:
        return self.diagnosis.stretch_ratio

    @property
    def corrected_filename(self) -> str:
        return f"{Path(self.diagnosis.asset.filename).stem}_drift_corrected.flac"


@dataclass(frozen=True)
class CheckClip:
    timeline_start_seconds: float
    before_path: Path
    after_path: Path


@dataclass(frozen=True)
class DriftPreviewResult:
    corrected_path: Path
    corrected_duration_seconds: float
    clips: List[CheckClip]


@dataclass(frozen=True)
class DriftCorrectionResult:
    records: List[MediaArtifactRecord]
    track_ids: List[str]
    offset_result: AuphonicOffsetResult


# ---- Planning ----


def plan_drift_correction(
    *,
    config: AppConfig,
    runtime_paths: RuntimePaths,
    db_file: str,
    session: SessionRecord,
    filename: str,
    cozytrack_client: Optional[CozytrackClientProtocol] = None,
    duration_probe: DurationProbe = probe_audio_duration_from_packets,
) -> DriftCorrectionPlan:
    if not session.cozytrack_session_id:
        raise AuphonicError(
            f"Drift correction needs Cozytrack start times (createdAt) for every "
            f"track; session {session.session_uid} has no Cozytrack session."
        )
    timing = load_offset_timing(
        config=config,
        runtime_paths=runtime_paths,
        db_file=db_file,
        session=session,
        cozytrack_client=cozytrack_client,
        duration_probe=duration_probe,
        require_start_times=True,
    )

    wanted = filename.strip().lower()
    matches = [
        item for item in timing.asset_durations if item.asset.filename.lower() == wanted
    ]
    if not matches:
        names = ", ".join(item.asset.filename for item in timing.asset_durations)
        raise AuphonicError(
            f"No spoken track named {filename} in session {session.session_uid}; "
            f"tracks: {names}"
        )
    target = matches[0]
    if target is timing.reference:
        raise AuphonicError(
            f"{target.asset.filename} is the reference (longest) track; drift "
            "correction stretches another track to match it. If the reference "
            "itself drifted, every other track will be flagged instead."
        )

    diagnoses = diagnose_offset_timing(
        asset_durations=timing.asset_durations,
        reference=timing.reference,
        created_at_by_source_id=timing.created_at_by_source_id,
    )
    diagnosis = next(d for d in diagnoses if d.asset is target.asset)
    if not diagnosis.flagged:
        raise AuphonicError(
            f"{target.asset.filename} is within the "
            f"{_OFFSET_CREATED_AT_TOLERANCE_SECONDS:.3f}s tolerance (off by "
            f"{diagnosis.lost_seconds:+.3f}s); no drift correction needed."
        )
    if diagnosis.created_at_offset_seconds < 0 and not any(
        not other.flagged for other in diagnoses if other is not diagnosis
    ):
        # Everyone stops together, so the track that started first should be
        # the longest. One that started earlier yet is shorter means either it
        # lost time or the reference gained time (fast clock). Another track
        # that agrees with the reference settles it: the reference is healthy.
        # With no such track, stretching this one could "fix" healthy audio.
        raise AuphonicError(
            f"{target.asset.filename} started "
            f"{abs(diagnosis.created_at_offset_seconds):.3f}s before the reference "
            f"{timing.reference.asset.filename} yet is shorter, and no other "
            f"track agrees with {timing.reference.asset.filename}'s timing. The "
            f"reference may have gained time (its clock ran fast), in which case "
            f"stretching {target.asset.filename} would be wrong. Correct this "
            "session by hand."
        )
    if abs(diagnosis.ppm) > MAX_DRIFT_PPM:
        raise AuphonicError(
            f"{target.asset.filename} is off by {diagnosis.lost_seconds:+.3f}s "
            f"({diagnosis.ppm:+.0f} ppm), which exceeds the {MAX_DRIFT_PPM:.0f} ppm "
            "limit for clock drift. This looks like missing audio, a late start "
            "or a wrong stop, not drift; fix it by hand."
        )

    return DriftCorrectionPlan(
        session_uid=session.session_uid,
        production_id=session.auphonic_production_id or "",
        diagnosis=diagnosis,
        reference=timing.reference,
        other_diagnoses=[d for d in diagnoses if d is not diagnosis],
    )


# ---- Rendering ----


# ffmpeg's asetrate takes a whole-number rate, so relabelling at the source
# rate could be off by up to 0.5 Hz: ~10 ppm at 48 kHz, ~75 ms over two hours.
# Relabelling after upsampling by this factor keeps the error to ~2 ppm.
_STRETCH_UPSAMPLE_FACTOR = 5


def stretch_filter(sample_rate: int, stretch_ratio: float) -> tuple:
    """ffmpeg filter that lengthens audio by ``stretch_ratio``, and the ratio
    it actually achieves after whole-number rate rounding."""
    upsampled = sample_rate * _STRETCH_UPSAMPLE_FACTOR
    relabelled = int(round(upsampled / stretch_ratio))
    audio_filter = (
        f"aresample={upsampled},asetrate={relabelled},aresample={sample_rate}"
    )
    return audio_filter, upsampled / relabelled


def render_drift_corrected_track(
    source: Path, destination: Path, *, stretch_ratio: float
) -> None:
    """Resample ``source`` so it plays ``stretch_ratio`` times as long.

    Relabelling the sample rate and resampling back changes length without a
    time-stretch algorithm's artifacts; the pitch moves by under a cent for
    realistic drift, which is inaudible.
    """
    ffmpeg = _require_tool("ffmpeg")
    sample_rate = _probe_sample_rate(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.stem}.podline-tmp.flac")
    if temporary.exists():
        temporary.unlink()
    audio_filter, _achieved = stretch_filter(sample_rate, stretch_ratio)
    result = subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(source),
            "-af", audio_filter,
            "-sample_fmt", "s16",
            "-c:a", "flac",
            str(temporary),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        if temporary.exists():
            temporary.unlink()
        raise AuphonicError(
            f"ffmpeg failed to render drift-corrected {destination.name}: "
            f"{(result.stderr or result.stdout)[:300]}"
        )
    temporary.replace(destination)


def ensure_corrected_track(
    *,
    config: AppConfig,
    runtime_paths: RuntimePaths,
    plan: DriftCorrectionPlan,
    out_dir: Path,
    duration_probe: DurationProbe = probe_audio_duration_from_packets,
) -> Path:
    """Return the rendered corrected track, rendering it unless an earlier
    render came from the same source audio with the same stretch."""
    corrected_path = out_dir / plan.corrected_filename
    stamp_path = corrected_path.with_name(corrected_path.name + ".source.json")
    stamp = _render_stamp(plan)
    if corrected_path.exists() and stamp_path.exists():
        try:
            recorded = json.loads(stamp_path.read_text())
            reusable = (
                {key: recorded.get(key) for key in stamp} == stamp
                and recorded.get("rendered_sha256") == sha256_of_file(corrected_path)
            )
        except (OSError, ValueError, AttributeError):
            reusable = False
        if reusable:
            try:
                _checked_corrected_duration(plan, corrected_path, duration_probe)
                return corrected_path
            except AuphonicError:
                pass  # damaged render; render again
    if stamp_path.exists():
        stamp_path.unlink()
    source = _materialize(config, runtime_paths, plan.diagnosis.asset)
    render_drift_corrected_track(
        source, corrected_path, stretch_ratio=plan.stretch_ratio
    )
    stamp_path.write_text(
        json.dumps(
            {**stamp, "rendered_sha256": sha256_of_file(corrected_path)},
            sort_keys=True,
        )
    )
    return corrected_path


def _render_stamp(plan: DriftCorrectionPlan) -> Dict:
    return {
        "source_sha256": plan.diagnosis.asset.sha256,
        "stretch_ratio": repr(plan.stretch_ratio),
        "upsample_factor": _STRETCH_UPSAMPLE_FACTOR,
    }


def preview_drift_correction(
    *,
    config: AppConfig,
    runtime_paths: RuntimePaths,
    plan: DriftCorrectionPlan,
    out_dir: Path,
    corrected_tracks: Optional[Dict[str, Path]] = None,
    duration_probe: DurationProbe = probe_audio_duration_from_packets,
) -> DriftPreviewResult:
    """Render the corrected track and before/after clips. Uploads nothing.

    ``corrected_tracks`` maps role to rendered file for every track being
    corrected together. The after clips use them for the other speakers too;
    otherwise those speakers' own drift would still be heard there.
    """
    source = _materialize(config, runtime_paths, plan.diagnosis.asset)
    corrected_path = ensure_corrected_track(
        config=config,
        runtime_paths=runtime_paths,
        plan=plan,
        out_dir=out_dir,
        duration_probe=duration_probe,
    )
    corrected_duration = _checked_corrected_duration(
        plan, corrected_path, duration_probe
    )

    # Timeline = the reference track's time. The target sits at its Cozytrack
    # start; other tracks at their usual length-based offsets, except another
    # drifting track, whose length is wrong too, which sits at its start time.
    others = [(plan.reference.asset, 0.0)] + [
        (
            d.asset,
            d.created_at_offset_seconds if d.flagged else d.duration_offset_seconds,
        )
        for d in plan.other_diagnoses
    ]
    other_paths = [
        (_materialize(config, runtime_paths, asset), offset) for asset, offset in others
    ]
    corrected_tracks = corrected_tracks or {}
    corrected_other_paths = [
        (corrected_tracks.get(asset.role, path), offset)
        for (asset, _offset), (path, offset) in zip(others, other_paths)
    ]
    target_activity = _shift_activity(
        speech_activity_from_levels(measure_speech_levels(corrected_path)),
        plan.start_offset_seconds,
    )
    other_activity = [
        _shift_activity(speech_activity_from_levels(measure_speech_levels(path)), offset)
        for path, offset in corrected_other_paths
    ]
    earliest = max(plan.start_offset_seconds, *(offset for _p, offset in other_paths))
    timeline_end = plan.reference.duration_seconds
    starts = choose_check_windows(
        target_activity=target_activity,
        other_activity=other_activity,
        frames_per_second=FRAMES_PER_SECOND,
        window_seconds=CHECK_CLIP_SECONDS,
        bins=CHECK_CLIP_BINS,
        earliest_start_seconds=earliest,
        latest_start_seconds=timeline_end - CHECK_CLIP_SECONDS,
    )

    clips = []
    for start in starts:
        label = f"{int(start) // 60:02d}m{int(start) % 60:02d}s"
        before = out_dir / f"{label}_before.mp3"
        after = out_dir / f"{label}_after.mp3"
        for target_path, mix_paths, clip_path in (
            (source, other_paths, before),
            (corrected_path, corrected_other_paths, after),
        ):
            _render_check_clip(
                clip_path,
                start=start,
                target=(target_path, plan.start_offset_seconds),
                reference=mix_paths[0],
                others=mix_paths[1:],
            )
        clips.append(CheckClip(start, before, after))
    return DriftPreviewResult(
        corrected_path=corrected_path,
        corrected_duration_seconds=corrected_duration,
        clips=clips,
    )


# ---- Applying ----


def apply_drift_correction(
    *,
    config: AppConfig,
    runtime_paths: RuntimePaths,
    db_file: str,
    session: SessionRecord,
    plan: DriftCorrectionPlan,
    corrected_path: Path,
    client: Optional[AuphonicClientProtocol] = None,
    cozytrack_client: Optional[CozytrackClientProtocol] = None,
    duration_probe: DurationProbe = probe_audio_duration_from_packets,
    storage: Optional[MediaStorage] = None,
) -> DriftCorrectionResult:
    """Apply a single correction; see ``apply_drift_corrections``."""
    return apply_drift_corrections(
        config=config,
        runtime_paths=runtime_paths,
        db_file=db_file,
        session=session,
        corrections=[(plan, corrected_path)],
        client=client,
        cozytrack_client=cozytrack_client,
        duration_probe=duration_probe,
        storage=storage,
    )


def apply_drift_corrections(
    *,
    config: AppConfig,
    runtime_paths: RuntimePaths,
    db_file: str,
    session: SessionRecord,
    corrections: Sequence[Tuple[DriftCorrectionPlan, Path]],
    client: Optional[AuphonicClientProtocol] = None,
    cozytrack_client: Optional[CozytrackClientProtocol] = None,
    duration_probe: DurationProbe = probe_audio_duration_from_packets,
    storage: Optional[MediaStorage] = None,
) -> DriftCorrectionResult:
    """Upload corrected tracks, re-point their Auphonic slots, apply offsets.

    Ordered so a failure leaves a state the same command can retry:

    1. Check everything that can be checked first: every drifting track is
       being corrected, each render has the planned length, the production
       accepts changes, and each track's Auphonic slot is found.
    2. Upload the corrected files to S3. This changes nothing that Podline
       or Auphonic reads.
    3. Point each Auphonic slot at its corrected file. A slot that already
       points there (from an earlier, interrupted attempt) is matched too.
    4. Only then register the corrected artifacts locally, so Podline never
       selects a corrected track that Auphonic does not have.
    5. Apply offsets with the normal planner.
    """
    if not corrections:
        raise AuphonicError("No drift corrections to apply")
    plans = [plan for plan, _path in corrections]
    _require_all_drifting_tracks(plans, session.session_uid)

    client = client or AuphonicClient(config)
    production_id = plans[0].production_id
    details = inspect_production(config, production_id, client=client)
    _validate_offset_production_state(details)
    inspected = details.get("multi_input_files") or []
    service_id = resolve_auphonic_service_id(config)
    storage = storage or MediaStorage(config.storage)

    staged = []
    for plan, corrected_path in corrections:
        duration = _checked_corrected_duration(plan, corrected_path, duration_probe)
        track = _find_track_for_correction(inspected, plan)
        track_id = str(track.get("id") or "").strip()
        if not track_id:
            raise AuphonicError(
                f"Auphonic track for {plan.diagnosis.asset.filename} has no id"
            )
        staged.append((plan, corrected_path, duration, track_id))

    _require_projected_timing_in_tolerance(
        config=config,
        runtime_paths=runtime_paths,
        db_file=db_file,
        session=session,
        measured={
            plan.diagnosis.asset.role: (corrected_path.name, duration)
            for plan, corrected_path, duration, _track_id in staged
        },
        cozytrack_client=cozytrack_client,
        duration_probe=duration_probe,
        inspected=inspected,
    )

    uploaded = []
    for plan, corrected_path, duration, track_id in staged:
        sha256 = sha256_of_file(corrected_path)
        key = storage.key_for(
            session_uid=session.session_uid,
            kind=ArtifactKind.RAW_TRACK_CORRECTED.value,
            sha256=sha256,
            filename=corrected_path.name,
        )
        try:
            s3_uri = storage.upload_file(
                local_path=corrected_path,
                key=key,
                content_type="audio/flac",
                sha256=sha256,
            )
        except StorageError as exc:
            raise AuphonicError(str(exc)) from exc
        uploaded.append((plan, corrected_path, duration, track_id, sha256, key, s3_uri))

    for plan, _path, _duration, track_id, _sha, key, _uri in uploaded:
        client.attach_service_input(production_id, track_id, service_id, key)

    # Confirm Auphonic stored each corrected input before Podline starts
    # using it, so the two never silently disagree about which audio is live.
    attached = inspect_production(config, production_id, client=client)
    attached_tracks = attached.get("multi_input_files") or []
    for _plan, corrected_path, _duration, track_id, _sha, key, _uri in uploaded:
        track = _find_multi_input_track_by_id(attached_tracks, track_id)
        stored = str((track or {}).get("input_file") or "").strip()
        if not stored_input_matches_key(stored, key):
            raise AuphonicError(
                f"Auphonic track {track_id} still lists "
                f"{_input_file_basename(stored) or 'no input'} "
                f"({redact_url(stored) if stored else 'none'}) "
                f"after attaching {key}; nothing was recorded in Podline. "
                "Re-run the same command to retry."
            )

    # One transaction: either every corrected track becomes active in Podline
    # or none does, so an interruption never strands a half-applied set.
    artifacts = []
    details = []
    for plan, corrected_path, duration, track_id, sha256, _key, s3_uri in uploaded:
        asset = plan.diagnosis.asset
        artifacts.append(
            {
                "kind": ArtifactKind.RAW_TRACK_CORRECTED.value,
                "role": asset.role,
                "filename": corrected_path.name,
                "content_type": "audio/flac",
                "byte_size": corrected_path.stat().st_size,
                "sha256": sha256,
                "duration_seconds": duration,
                "s3_uri": s3_uri,
                "source_provider": asset.source_provider,
                "source_id": asset.source_id,
            }
        )
        details.append(
            f"drift-corrected {asset.filename}: off by "
            f"{plan.diagnosis.lost_seconds:+.3f}s ({plan.diagnosis.ppm:+.0f} ppm), "
            f"stretched x{plan.stretch_ratio:.6f} to {corrected_path.name} "
            f"({duration:.3f}s) and attached to Auphonic track {track_id}"
        )
    records = register_media_artifacts_with_events(
        db_file,
        session_uid=session.session_uid,
        artifacts=artifacts,
        details=details,
        timestamp=datetime.now(timezone.utc).isoformat(),
    )

    try:
        offset_result = offset_session_auphonic_production(
            config=config,
            runtime_paths=runtime_paths,
            db_file=db_file,
            session=session,
            apply=True,
            client=client,
            cozytrack_client=cozytrack_client,
            duration_probe=duration_probe,
        )
    except AuphonicError as exc:
        raise AuphonicError(
            f"Corrected tracks are uploaded, attached and recorded, but applying "
            f"offsets failed: {exc}. Finish with: pod auphonic-offset "
            f"{session.session_uid} --apply"
        ) from exc
    return DriftCorrectionResult(
        records=records,
        track_ids=[item[3] for item in uploaded],
        offset_result=offset_result,
    )


def _require_projected_timing_in_tolerance(
    *,
    config: AppConfig,
    runtime_paths: RuntimePaths,
    db_file: str,
    session: SessionRecord,
    measured: Dict[str, Tuple[str, float]],
    cozytrack_client: Optional[CozytrackClientProtocol],
    duration_probe: DurationProbe,
    inspected: List[Dict],
) -> None:
    """Re-plan with the rendered files' measured lengths before changing
    anything. A render a few ms long can become the new reference and shift
    every other track's expected length, so the final plan is checked
    against the same tolerance the offset command will apply."""
    timing = load_offset_timing(
        config=config,
        runtime_paths=runtime_paths,
        db_file=db_file,
        session=session,
        cozytrack_client=cozytrack_client,
        duration_probe=duration_probe,
        require_start_times=True,
    )
    projected = []
    for item in timing.asset_durations:
        if item.asset.role in measured:
            filename, duration = measured[item.asset.role]
            asset = dataclass_replace(
                item.asset, filename=filename, duration_seconds=duration
            )
            projected.append(AuphonicAssetDuration(asset=asset, duration_seconds=duration))
        else:
            projected.append(item)
    reference = max(projected, key=lambda item: item.duration_seconds)
    flagged = [
        diagnosis
        for diagnosis in diagnose_offset_timing(
            asset_durations=projected,
            reference=reference,
            created_at_by_source_id=timing.created_at_by_source_id,
        )
        if diagnosis.flagged
    ]
    if flagged:
        details = "; ".join(
            f"{d.asset.filename} off by {d.lost_seconds:+.3f}s" for d in flagged
        )
        raise AuphonicError(
            f"With the corrected tracks measured as rendered, offsets against "
            f"{reference.asset.filename} would still be outside the "
            f"{_OFFSET_CREATED_AT_TOLERANCE_SECONDS:.3f}s tolerance ({details}). "
            "Nothing was uploaded or changed. Fix the remaining tracks by hand."
        )
    # Every other track that will get a nonzero offset needs its Auphonic slot;
    # find out now rather than after the corrected inputs are attached.
    for item in projected:
        if item is reference or item.asset.role in measured:
            continue
        if item.duration_seconds != reference.duration_seconds:
            _find_multi_input_track_for_asset(inspected, item.asset)


def _require_all_drifting_tracks(
    plans: Sequence[DriftCorrectionPlan], session_uid: str
) -> None:
    """Refuse before any change unless every drifting track is corrected.

    Offsets are only applied once no track is outside tolerance, so
    correcting one of two drifting tracks would change the production and
    then stop with an error."""
    chosen = {plan.diagnosis.asset.filename for plan in plans}
    if len(chosen) != len(plans):
        raise AuphonicError("The same track was given to --correct-drift twice")
    references = {plan.reference.asset.filename for plan in plans}
    if len(references) != 1:
        raise AuphonicError("Drift corrections were planned against different references")
    remaining = sorted(
        diagnosis.asset.filename
        for plan in plans
        for diagnosis in plan.other_diagnoses
        if diagnosis.flagged and diagnosis.asset.filename not in chosen
    )
    if remaining:
        flags = " ".join(f"--correct-drift {name}" for name in sorted(chosen | set(remaining)))
        raise AuphonicError(
            f"{', '.join(dict.fromkeys(remaining))} also disagree with their "
            "Cozytrack start times. Offsets can only be applied once every "
            "drifting track is corrected, so nothing was changed. Preview each "
            "one, then apply them together: "
            f"pod auphonic-offset {session_uid} {flags} --apply"
        )


def stored_input_matches_key(stored: str, key: str) -> bool:
    """True when Auphonic's ``input_file`` readback names the uploaded key.

    Auphonic may report the bare key, a path with a bucket prefix, or a URL.
    The key embeds the content hash, so matching the whole key also catches an
    earlier render of the same filename left attached by an interrupted run.
    A bare filename carries no hash; it can only be matched by name.
    """
    text = str(stored or "").strip()
    if not text:
        return False
    parsed = urlparse(text)
    path = parsed.path if parsed.scheme or parsed.netloc else text
    path = unquote(path.split("?", 1)[0]).strip("/")
    if "/" not in path:
        return path == Path(key).name
    return path == key or path.endswith("/" + key)


def _find_track_for_correction(
    multi_input_files: List[Dict], plan: DriftCorrectionPlan
) -> Dict:
    """The Auphonic slot holding this track: still on the raw file, or
    already re-pointed at the corrected file by an interrupted attempt."""
    names = {
        plan.diagnosis.asset.filename.lower(),
        plan.corrected_filename.lower(),
    }
    matches = [
        track
        for track in multi_input_files
        if _input_file_basename(track.get("input_file")).lower() in names
    ]
    if len(matches) == 1:
        return matches[0]
    # Fall back to the standard matcher for its detailed error message.
    return _find_multi_input_track_for_asset(multi_input_files, plan.diagnosis.asset)


# ---- Speech activity and clip selection ----


def measure_speech_levels(path: Path) -> List[float]:
    """RMS level (dB) of each 50 ms frame of ``path``, via ffmpeg."""
    ffmpeg = _require_tool("ffmpeg")
    samples_per_frame = 8000 // FRAMES_PER_SECOND
    result = subprocess.run(
        [
            ffmpeg, "-hide_banner", "-loglevel", "error",
            "-i", str(path),
            "-ac", "1",
            "-af",
            (
                f"aresample=8000,asetnsamples=n={samples_per_frame}:p=0,"
                "astats=metadata=1:reset=1,"
                "ametadata=mode=print:key=lavfi.astats.Overall.RMS_level:file=-"
            ),
            "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise AuphonicError(
            f"ffmpeg failed to measure speech levels for {path.name}: "
            f"{result.stderr[:300]}"
        )
    return parse_rms_levels(result.stdout)


def parse_rms_levels(text: str) -> List[float]:
    key = "lavfi.astats.Overall.RMS_level="
    levels = []
    for line in text.splitlines():
        if not line.startswith(key):
            continue
        value = line[len(key):].strip()
        try:
            level = float(value)
        except ValueError:
            level = -120.0
        if level != level or level < -120.0:  # nan or -inf
            level = -120.0
        levels.append(level)
    return levels


def speech_activity_from_levels(
    levels: Sequence[float], *, smoothing_frames: int = 6
) -> List[bool]:
    """Mark frames as speech when well above that track's own noise floor."""
    if not levels:
        return []
    ordered = sorted(levels)
    floor = _percentile(ordered, 0.20)
    peak = _percentile(ordered, 0.97)
    threshold = floor + 0.45 * (peak - floor)
    raw = [1 if level > threshold else 0 for level in levels]
    half = smoothing_frames // 2
    prefix = [0]
    for value in raw:
        prefix.append(prefix[-1] + value)
    activity = []
    for index in range(len(raw)):
        low = max(0, index - half)
        high = min(len(raw), index + smoothing_frames - half)
        activity.append((prefix[high] - prefix[low]) / smoothing_frames > 0.3)
    return activity


def choose_check_windows(
    *,
    target_activity: Sequence[bool],
    other_activity: Sequence[Sequence[bool]],
    frames_per_second: int,
    window_seconds: int = CHECK_CLIP_SECONDS,
    bins: int = CHECK_CLIP_BINS,
    step_seconds: int = 5,
    min_speech_share: float = 0.10,
    earliest_start_seconds: float = 0.0,
    latest_start_seconds: Optional[float] = None,
) -> List[float]:
    """Pick one window per stretch of the timeline where the target and the
    others trade turns or overlap: the moments where a timing error is
    audible. Returns window start times in seconds on the timeline."""
    total = len(target_activity)
    others = [
        any(track[index] for track in other_activity if index < len(track))
        for index in range(total)
    ]
    window = window_seconds * frames_per_second
    step = step_seconds * frames_per_second
    if total < window or bins < 1:
        return []
    bin_frames = total / bins
    best: Dict[int, tuple] = {}
    for start in range(0, total - window + 1, step):
        # Bounds apply before scoring, so an out-of-range window can't take a
        # bin away from a valid runner-up.
        if start < earliest_start_seconds * frames_per_second:
            continue
        if (
            latest_start_seconds is not None
            and start > latest_start_seconds * frames_per_second
        ):
            continue
        target = target_activity[start:start + window]
        other = others[start:start + window]
        if (
            sum(target) < min_speech_share * window
            or sum(other) < min_speech_share * window
        ):
            continue
        handoffs = 0
        last = None
        for t_on, o_on in zip(target[::2], other[::2]):
            current = "t" if t_on and not o_on else "o" if o_on and not t_on else None
            if current and last and current != last:
                handoffs += 1
            if current:
                last = current
        overlap_seconds = sum(
            1 for t_on, o_on in zip(target, other) if t_on and o_on
        ) / frames_per_second
        score = handoffs + overlap_seconds
        if score <= 0:
            continue
        bin_index = min(bins - 1, int(start / bin_frames))
        if bin_index not in best or score > best[bin_index][0]:
            best[bin_index] = (score, start)
    return [best[key][1] / frames_per_second for key in sorted(best)]


# ---- Helpers ----


def _render_check_clip(
    destination: Path,
    *,
    start: float,
    target: tuple,
    reference: tuple,
    others: List[tuple],
) -> None:
    """Mix a clip on the timeline: target right, reference centre, others left."""
    ffmpeg = _require_tool("ffmpeg")
    inputs = []
    filters = []
    labels = []
    placements = (
        [(target, "0.2*c0", "0.8*c0")]
        + [(reference, "0.55*c0", "0.55*c0")]
        + [(other, "0.8*c0", "0.2*c0") for other in others]
    )
    for index, ((path, offset), left, right) in enumerate(placements):
        inputs += [
            "-ss", f"{max(0.0, start - offset):.3f}",
            "-t", str(CHECK_CLIP_SECONDS),
            "-i", str(path),
        ]
        filters.append(
            f"[{index}:a]aformat=channel_layouts=mono,dynaudnorm,"
            f"pan=stereo|c0={left}|c1={right}[s{index}]"
        )
        labels.append(f"[s{index}]")
    filters.append(
        f"{''.join(labels)}amix=inputs={len(labels)}:normalize=0,alimiter[out]"
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *inputs,
         "-filter_complex", ";".join(filters), "-map", "[out]",
         "-c:a", "libmp3lame", "-q:a", "3", str(destination)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise AuphonicError(
            f"ffmpeg failed to render check clip {destination.name}: "
            f"{result.stderr[:300]}"
        )


def _shift_activity(activity: List[bool], offset_seconds: float) -> List[bool]:
    shift = int(round(offset_seconds * FRAMES_PER_SECOND))
    if shift >= 0:
        return [False] * shift + activity
    return activity[-shift:]


def _checked_corrected_duration(
    plan: DriftCorrectionPlan, corrected_path: Path, duration_probe: DurationProbe
) -> float:
    if not corrected_path.exists():
        raise AuphonicError(f"Corrected track not found: {corrected_path}")
    duration = float(duration_probe(corrected_path))
    if abs(duration - plan.target_duration_seconds) > CORRECTED_DURATION_TOLERANCE_SECONDS:
        raise AuphonicError(
            f"Corrected track {corrected_path.name} is {duration:.3f}s; expected "
            f"{plan.target_duration_seconds:.3f}s (±"
            f"{CORRECTED_DURATION_TOLERANCE_SECONDS:.2f}s). Re-render it."
        )
    return duration


def _materialize(
    config: AppConfig, runtime_paths: RuntimePaths, artifact: MediaArtifactRecord
) -> Path:
    try:
        return materialize_artifact_record(
            config=config, runtime_paths=runtime_paths, artifact=artifact
        )
    except Exception as exc:
        raise AuphonicError(
            f"Could not materialize {artifact.filename}: {exc}"
        ) from exc


def _probe_sample_rate(path: Path) -> int:
    ffprobe = _require_tool("ffprobe")
    result = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=sample_rate", "-of", "json", str(path)],
        capture_output=True,
        text=True,
    )
    try:
        return int(json.loads(result.stdout)["streams"][0]["sample_rate"])
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise AuphonicError(
            f"Could not read the sample rate of {path.name}: "
            f"{(result.stderr or result.stdout)[:300]}"
        ) from exc


def _percentile(ordered: Sequence[float], fraction: float) -> float:
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


def _require_tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise AuphonicError(f"{name} is required for drift correction")
    return path
