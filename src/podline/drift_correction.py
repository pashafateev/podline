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

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
from typing import Dict, List, Optional, Sequence

from podline.artifacts import materialize_artifact_record, store_artifact_file
from podline.auphonic import (
    AuphonicAssetDuration,
    AuphonicClient,
    AuphonicClientProtocol,
    AuphonicError,
    AuphonicOffsetResult,
    DurationProbe,
    TrackDriftDiagnosis,
    _OFFSET_CREATED_AT_TOLERANCE_SECONDS,
    _artifact_key,
    _find_multi_input_track_for_asset,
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
from podline.repository import record_session_event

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
    record: MediaArtifactRecord
    track_id: str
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
    timing = load_offset_timing(
        config=config,
        runtime_paths=runtime_paths,
        db_file=db_file,
        session=session,
        cozytrack_client=cozytrack_client,
        duration_probe=duration_probe,
    )
    if not timing.created_at_by_source_id:
        raise AuphonicError(
            f"Drift correction needs Cozytrack start times (createdAt) for every "
            f"track; session {session.session_uid} has none. It is only "
            "available for Cozytrack sessions with more than two tracks of "
            "different lengths."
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
    audio_filter = (
        f"asetrate={sample_rate / stretch_ratio:.6f},aresample={sample_rate}"
    )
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
    """Return the rendered corrected track, rendering it if missing or stale."""
    corrected_path = out_dir / plan.corrected_filename
    if corrected_path.exists():
        try:
            _checked_corrected_duration(plan, corrected_path, duration_probe)
            return corrected_path
        except AuphonicError:
            pass  # stale render from a different plan; render again
    source = _materialize(config, runtime_paths, plan.diagnosis.asset)
    render_drift_corrected_track(
        source, corrected_path, stretch_ratio=plan.stretch_ratio
    )
    return corrected_path


def preview_drift_correction(
    *,
    config: AppConfig,
    runtime_paths: RuntimePaths,
    plan: DriftCorrectionPlan,
    out_dir: Path,
    duration_probe: DurationProbe = probe_audio_duration_from_packets,
) -> DriftPreviewResult:
    """Render the corrected track and before/after clips. Uploads nothing."""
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

    # Timeline = the reference track's time. Other tracks sit at their usual
    # length-based offsets; the target sits at its Cozytrack start.
    others = [(plan.reference.asset, 0.0)] + [
        (d.asset, d.duration_offset_seconds) for d in plan.other_diagnoses
    ]
    other_paths = [
        (_materialize(config, runtime_paths, asset), offset) for asset, offset in others
    ]
    target_activity = _shift_activity(
        speech_activity_from_levels(measure_speech_levels(corrected_path)),
        plan.start_offset_seconds,
    )
    other_activity = [
        _shift_activity(speech_activity_from_levels(measure_speech_levels(path)), offset)
        for path, offset in other_paths
    ]
    earliest = max(plan.start_offset_seconds, *(offset for _p, offset in other_paths))
    timeline_end = plan.reference.duration_seconds
    starts = [
        start
        for start in choose_check_windows(
            target_activity=target_activity,
            other_activity=other_activity,
            frames_per_second=FRAMES_PER_SECOND,
            window_seconds=CHECK_CLIP_SECONDS,
            bins=CHECK_CLIP_BINS,
        )
        if start >= earliest and start + CHECK_CLIP_SECONDS <= timeline_end
    ]

    clips = []
    for start in starts:
        label = f"{int(start) // 60:02d}m{int(start) % 60:02d}s"
        before = out_dir / f"{label}_before.mp3"
        after = out_dir / f"{label}_after.mp3"
        for target_path, clip_path in ((source, before), (corrected_path, after)):
            _render_check_clip(
                clip_path,
                start=start,
                target=(target_path, plan.start_offset_seconds),
                reference=other_paths[0],
                others=other_paths[1:],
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
) -> DriftCorrectionResult:
    """Upload the corrected track, re-point its Auphonic slot, apply offsets."""
    client = client or AuphonicClient(config)
    details = inspect_production(config, plan.production_id, client=client)
    _validate_offset_production_state(details)
    track = _find_multi_input_track_for_asset(
        details.get("multi_input_files") or [], plan.diagnosis.asset
    )
    track_id = str(track.get("id") or "").strip()
    if not track_id:
        raise AuphonicError(
            f"Auphonic track for {plan.diagnosis.asset.filename} has no id"
        )
    corrected_duration = _checked_corrected_duration(
        plan, corrected_path, duration_probe
    )
    service_id = resolve_auphonic_service_id(config)

    asset = plan.diagnosis.asset
    record = store_artifact_file(
        config=config,
        runtime_paths=runtime_paths,
        db_file=db_file,
        session_uid=session.session_uid,
        kind=ArtifactKind.RAW_TRACK_CORRECTED.value,
        source_path=corrected_path,
        content_type="audio/flac",
        role=asset.role,
        duration_seconds=corrected_duration,
        source_provider=asset.source_provider,
        source_id=asset.source_id,
    )
    client.attach_service_input(
        plan.production_id, track_id, service_id, _artifact_key(config, record)
    )
    record_session_event(
        db_file,
        session_uid=session.session_uid,
        timestamp=datetime.now(timezone.utc).isoformat(),
        detail=(
            f"drift-corrected {asset.filename}: off by {plan.diagnosis.lost_seconds:+.3f}s "
            f"({plan.diagnosis.ppm:+.0f} ppm), stretched x{plan.stretch_ratio:.6f} to "
            f"{record.filename} ({corrected_duration:.3f}s) and attached to "
            f"Auphonic track {track_id}"
        ),
    )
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
    return DriftCorrectionResult(
        record=record, track_id=track_id, offset_result=offset_result
    )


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
