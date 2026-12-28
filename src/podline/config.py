from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

import yaml


@dataclass(frozen=True)
class PathsConfig:
    raw_root: Path
    deliverables_root: Path


@dataclass(frozen=True)
class PollingConfig:
    interval_seconds: int


@dataclass(frozen=True)
class NotificationsConfig:
    enabled: bool


@dataclass(frozen=True)
class AuphonicConfig:
    enabled: bool
    api_key: str
    base_url: str
    request_timeout_seconds: int
    poll_interval_seconds: int
    max_poll_attempts: int
    preset_ids: Dict[str, str]
    # UUID of the Amazon S3 external service registered in the Auphonic
    # account; productions attach S3 audio by key through this service.
    s3_service_id: str = ""


@dataclass(frozen=True)
class PodbeanConfig:
    enabled: bool
    client_id: str
    client_secret: str
    base_url: str
    podcast_id: str


@dataclass(frozen=True)
class CozytrackConfig:
    base_url: str
    api_key: str
    download_subdir: str
    request_timeout_seconds: int


@dataclass(frozen=True)
class StorageConfig:
    enabled: bool
    bucket: str
    region: str
    key_prefix: str
    profile: str = ""


@dataclass(frozen=True)
class EpisodeMetadataConfig:
    model: str = "gpt-5.6"
    reasoning_effort: str = "low"
    request_timeout_seconds: int = 120
    feed_url: str = "https://feed.podbean.com/sexdrunks/feed.xml"
    feed_timeout_seconds: float = 5
    title_history_limit: int = 20


@dataclass(frozen=True)
class AppConfig:
    runtime_home: Path
    paths: PathsConfig
    polling: PollingConfig
    notifications: NotificationsConfig
    auphonic: AuphonicConfig
    podbean: PodbeanConfig
    cozytrack: CozytrackConfig
    storage: StorageConfig
    config_file: Path
    episode_metadata: EpisodeMetadataConfig = field(
        default_factory=EpisodeMetadataConfig
    )


def _user_config_path() -> Path:
    return Path.home() / ".config" / "podline" / "config.yaml"


def default_config_path() -> Path:
    """The config used without --config. Either file of a pair selects it."""
    user_config = _user_config_path()
    for candidate in (user_config, Path.home() / "podline" / "config.yaml"):
        if candidate.is_file() or candidate.with_name("config.local.yaml").is_file():
            return candidate
    return user_config


def _default_config_data(runtime_home: Path) -> Dict[str, Any]:
    return {
        "runtime_home": str(runtime_home),
        "paths": {
            "raw_root": str(runtime_home / "recordings"),
            "deliverables_root": str(runtime_home / "deliverables"),
        },
        "polling": {"interval_seconds": 30},
        "notifications": {"enabled": False},
        "auphonic": {
            "enabled": False,
            "api_key": "",
            "base_url": "https://auphonic.com/api",
            "request_timeout_seconds": 600,
            "poll_interval_seconds": 10,
            "max_poll_attempts": 180,
            "preset_ids": {
                "transcript_refresh": "",
                "speakers_2": "",
                "speakers_3": "",
                "speakers_4": "",
            },
        },
        "podbean": {
            "enabled": False,
            "client_id": "",
            "client_secret": "",
            "base_url": "https://api.podbean.com/v1",
            "podcast_id": "",
        },
    }


def _read_config_data(config_path: Path) -> Dict[str, Any]:
    try:
        with config_path.open("r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except yaml.YAMLError as exc:
        # YAML errors quote the source text, which may hold API keys.
        mark = getattr(exc, "problem_mark", None)
        where = f" (near line {mark.line + 1})" if mark else ""
        raise ValueError(f"Config is not valid YAML: {config_path}{where}") from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"Config must contain a YAML mapping: {config_path}")
    return data


def _default_runtime_home(config_path: Path, *, explicit: bool) -> Path:
    """Where data lives when the config does not say.

    An explicitly chosen config keeps its data beside itself rather than in
    ~/podline, so a partial config for another account can never read or reset
    the default account's database.
    """
    if explicit and config_path != _user_config_path().resolve():
        return config_path.parent
    return Path.home() / "podline"


def _config_path_value(value: Any, base: Path) -> Path:
    """Expand ~ and read relative paths from the config's own folder."""
    return base / Path(str(value)).expanduser()


def load_config(config_path: Optional[Path] = None) -> AppConfig:
    explicit = config_path is not None
    if explicit:
        config_path = config_path.expanduser().resolve()
        if not config_path.is_file():
            raise FileNotFoundError(f"Config file not found: {config_path}")
    else:
        config_path = default_config_path()
    data = _read_config_data(config_path) if config_path.is_file() else {}

    local_config_path = config_path.with_name("config.local.yaml")
    if local_config_path.exists():
        data = _deep_merge(data, _read_config_data(local_config_path))

    base = config_path.parent
    configured_home = data.get("runtime_home")
    runtime_home = (
        _config_path_value(configured_home, base)
        if configured_home
        else _default_runtime_home(config_path, explicit=explicit)
    )
    data = _deep_merge(_default_config_data(runtime_home), data)

    return AppConfig(
        runtime_home=runtime_home,
        paths=PathsConfig(
            raw_root=_config_path_value(
                _require_nested(data, "paths", "raw_root"), base
            ),
            deliverables_root=_config_path_value(
                _require_nested(data, "paths", "deliverables_root"), base
            ),
        ),
        polling=PollingConfig(
            interval_seconds=int(_require_nested(data, "polling", "interval_seconds")),
        ),
        notifications=NotificationsConfig(
            enabled=bool(_require_nested(data, "notifications", "enabled")),
        ),
        auphonic=AuphonicConfig(
            enabled=bool(_require_nested(data, "auphonic", "enabled")),
            api_key=str(_require_nested(data, "auphonic", "api_key")),
            base_url=str(_require_nested(data, "auphonic", "base_url")),
            request_timeout_seconds=int(
                _require_nested(data, "auphonic", "request_timeout_seconds")
            ),
            poll_interval_seconds=int(
                _require_nested(data, "auphonic", "poll_interval_seconds")
            ),
            max_poll_attempts=int(
                _require_nested(data, "auphonic", "max_poll_attempts")
            ),
            preset_ids=dict(_require_nested(data, "auphonic", "preset_ids")),
            s3_service_id=str((data.get("auphonic") or {}).get("s3_service_id", "")),
        ),
        podbean=PodbeanConfig(
            enabled=bool(_require_nested(data, "podbean", "enabled")),
            client_id=str(_require_nested(data, "podbean", "client_id")),
            client_secret=str(_require_nested(data, "podbean", "client_secret")),
            base_url=str(_require_nested(data, "podbean", "base_url")),
            podcast_id=str(_require_nested(data, "podbean", "podcast_id")),
        ),
        cozytrack=_load_cozytrack_config(data),
        storage=_load_storage_config(data),
        config_file=config_path,
        episode_metadata=_load_episode_metadata_config(data),
    )


def _load_episode_metadata_config(data: Dict[str, Any]) -> EpisodeMetadataConfig:
    section = data.get("episode_metadata") or {}
    if not isinstance(section, dict):
        section = {}
    return EpisodeMetadataConfig(
        model=str(section.get("model", "gpt-5.6")),
        reasoning_effort=str(section.get("reasoning_effort", "low")),
        request_timeout_seconds=int(section.get("request_timeout_seconds", 120)),
        feed_url=str(
            section.get(
                "feed_url", "https://feed.podbean.com/sexdrunks/feed.xml"
            )
        ),
        feed_timeout_seconds=float(section.get("feed_timeout_seconds", 5)),
        title_history_limit=int(section.get("title_history_limit", 20)),
    )


def _load_storage_config(data: Dict[str, Any]) -> StorageConfig:
    section = data.get("storage") or {}
    if not isinstance(section, dict):
        section = {}
    key_prefix = str(section.get("key_prefix", "")).strip().strip("/")
    return StorageConfig(
        enabled=bool(section.get("enabled", False)),
        bucket=str(section.get("bucket", "")),
        region=str(section.get("region", "")),
        key_prefix=key_prefix,
        profile=str(section.get("profile", "")),
    )


def _load_cozytrack_config(data: Dict[str, Any]) -> CozytrackConfig:
    section = data.get("cozytrack") or {}
    if not isinstance(section, dict):
        section = {}
    download_subdir = str(section.get("download_subdir", "cozytrack"))
    _validate_download_subdir(download_subdir)
    return CozytrackConfig(
        base_url=str(section.get("base_url", "http://localhost:3000")),
        api_key=str(section.get("api_key", "")),
        download_subdir=download_subdir,
        request_timeout_seconds=int(section.get("request_timeout_seconds", 600)),
    )


def _validate_download_subdir(value: str) -> None:
    stripped = value.strip()
    if not stripped:
        return
    candidate = Path(stripped)
    if candidate.is_absolute():
        raise ValueError(
            f"cozytrack.download_subdir must be a relative path, got absolute: {value!r}"
        )
    if any(part == ".." for part in candidate.parts):
        raise ValueError(
            f"cozytrack.download_subdir must not contain '..' segments: {value!r}"
        )


def _require_nested(data: Dict[str, Any], section: str, key: str) -> Any:
    section_data = data.get(section)
    if not isinstance(section_data, dict):
        raise ValueError(f"Missing required config section: {section}")
    if key not in section_data:
        raise ValueError(f"Missing required config key: {section}.{key}")
    return section_data[key]


def _deep_merge(base: Dict[str, Any], overlay: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged
