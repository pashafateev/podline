from pathlib import Path

import pytest

from podline.config import load_config


def test_load_config(tmp_path: Path) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        """
runtime_home: /tmp/podline
paths:
  raw_root: /tmp/raw
  deliverables_root: /tmp/deliverables
polling:
  interval_seconds: 30
notifications:
  enabled: true
auphonic:
  enabled: false
  api_key: ""
  base_url: https://auphonic.example/api
  request_timeout_seconds: 600
  poll_interval_seconds: 10
  max_poll_attempts: 180
  preset_ids:
    speakers_2: ""
    speakers_3: ""
    speakers_4: ""
podbean:
  enabled: false
  client_id: ""
  client_secret: ""
  base_url: https://api.podbean.example/v1
  podcast_id: ""
""".strip()
        + "\n",
        encoding="utf-8",
    )

    config = load_config(config_file)

    assert config.runtime_home == Path("/tmp/podline")
    assert config.paths.raw_root == Path("/tmp/raw")
    assert config.polling.interval_seconds == 30
    assert config.auphonic.base_url == "https://auphonic.example/api"
    assert config.auphonic.max_poll_attempts == 180
    assert config.auphonic.request_timeout_seconds == 600
    assert config.podbean.base_url == "https://api.podbean.example/v1"
    assert config.episode_metadata.model == "gpt-5.6"
    assert config.episode_metadata.reasoning_effort == "low"
    assert config.episode_metadata.request_timeout_seconds == 120
    assert (
        config.episode_metadata.feed_url
        == "https://feed.podbean.com/sexdrunks/feed.xml"
    )
    assert config.episode_metadata.feed_timeout_seconds == 5
    assert config.episode_metadata.title_history_limit == 20


def test_load_config_overlays_local_config(tmp_path: Path) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        """
runtime_home: /tmp/podline
paths:
  raw_root: /tmp/raw
  deliverables_root: /tmp/deliverables
polling:
  interval_seconds: 30
notifications:
  enabled: true
auphonic:
  enabled: false
  api_key: ""
  base_url: https://auphonic.example/api
  request_timeout_seconds: 600
  poll_interval_seconds: 10
  max_poll_attempts: 180
  preset_ids:
    speakers_2: ""
    speakers_3: ""
    speakers_4: ""
podbean:
  enabled: false
  client_id: ""
  client_secret: ""
  base_url: https://api.podbean.example/v1
  podcast_id: ""
""".strip()
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "config.local.yaml").write_text(
        """
paths:
  raw_root: /tmp/real-recordings
auphonic:
  enabled: true
  api_key: secret-token
  request_timeout_seconds: 1200
  preset_ids:
    speakers_2: preset-2
podbean:
  podcast_id: my-podcast-id
""".strip()
        + "\n",
        encoding="utf-8",
    )

    config = load_config(config_file)

    assert config.paths.raw_root == Path("/tmp/real-recordings")
    assert config.auphonic.enabled is True
    assert config.auphonic.api_key == "secret-token"
    assert config.auphonic.request_timeout_seconds == 1200
    assert config.auphonic.preset_ids["speakers_2"] == "preset-2"
    assert config.auphonic.preset_ids["speakers_3"] == ""
    assert config.podbean.podcast_id == "my-podcast-id"


def test_load_config_overrides_episode_metadata_defaults(tmp_path: Path) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        """
runtime_home: /tmp/podline
paths:
  raw_root: /tmp/raw
  deliverables_root: /tmp/deliverables
polling:
  interval_seconds: 30
notifications:
  enabled: true
auphonic:
  enabled: false
  api_key: ""
  base_url: https://auphonic.example/api
  request_timeout_seconds: 600
  poll_interval_seconds: 10
  max_poll_attempts: 180
  preset_ids: {}
podbean:
  enabled: false
  client_id: ""
  client_secret: ""
  base_url: https://api.podbean.example/v1
  podcast_id: ""
episode_metadata:
  model: gpt-5.6-terra
  reasoning_effort: medium
  request_timeout_seconds: 45
  feed_url: https://podcast.example/feed.xml
  feed_timeout_seconds: 8
  title_history_limit: 12
""".strip()
        + "\n",
        encoding="utf-8",
    )

    config = load_config(config_file)

    assert config.episode_metadata.model == "gpt-5.6-terra"
    assert config.episode_metadata.reasoning_effort == "medium"
    assert config.episode_metadata.request_timeout_seconds == 45
    assert config.episode_metadata.feed_url == "https://podcast.example/feed.xml"
    assert config.episode_metadata.feed_timeout_seconds == 8
    assert config.episode_metadata.title_history_limit == 12


_BASE_CONFIG = """
runtime_home: /tmp/podline
paths:
  raw_root: /tmp/raw
  deliverables_root: /tmp/deliverables
polling:
  interval_seconds: 30
notifications:
  enabled: true
auphonic:
  enabled: false
  api_key: ""
  base_url: https://auphonic.example/api
  request_timeout_seconds: 600
  poll_interval_seconds: 10
  max_poll_attempts: 180
  preset_ids:
    speakers_2: ""
    speakers_3: ""
    speakers_4: ""
podbean:
  enabled: false
  client_id: ""
  client_secret: ""
  base_url: https://api.podbean.example/v1
  podcast_id: ""
cozytrack:
  base_url: http://localhost:3000
  api_key: ""
  download_subdir: {subdir}
"""


@pytest.mark.parametrize(
    "subdir",
    [
        "/etc/passwd",
        "../escape",
        "cozytrack/../../etc",
        "a/../../b",
    ],
)
def test_load_config_rejects_unsafe_download_subdir(tmp_path: Path, subdir: str) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        _BASE_CONFIG.format(subdir=repr(subdir)).strip() + "\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="download_subdir"):
        load_config(config_file)


def test_load_config_accepts_safe_download_subdir(tmp_path: Path) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        _BASE_CONFIG.format(subdir="cozytrack").strip() + "\n",
        encoding="utf-8",
    )

    config = load_config(config_file)
    assert config.cozytrack.download_subdir == "cozytrack"


def _minimal_config(tmp_path: Path, extra: str = "") -> Path:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        """
runtime_home: /tmp/podline
paths:
  raw_root: /tmp/raw
  deliverables_root: /tmp/deliverables
polling:
  interval_seconds: 30
notifications:
  enabled: true
auphonic:
  enabled: false
  api_key: ""
  base_url: https://auphonic.example/api
  request_timeout_seconds: 600
  poll_interval_seconds: 10
  max_poll_attempts: 180
  preset_ids: {}
podbean:
  enabled: false
  client_id: ""
  client_secret: ""
  base_url: https://api.podbean.example/v1
  podcast_id: ""
""".strip()
        + "\n"
        + extra,
        encoding="utf-8",
    )
    return config_file


def test_workflow_preview_defaults_false(tmp_path: Path) -> None:
    config = load_config(_minimal_config(tmp_path))

    assert config.workflow.preview_before_render is False


def test_workflow_preview_read_from_yaml(tmp_path: Path) -> None:
    config = load_config(
        _minimal_config(tmp_path, "workflow:\n  preview_before_render: true\n")
    )

    assert config.workflow.preview_before_render is True


@pytest.mark.parametrize(
    "section",
    [
        "workflow: true\n",
        "workflow: [preview_before_render]\n",
        'workflow:\n  preview_before_render: "false"\n',
        "workflow:\n  preview_before_render: 1\n",
    ],
)
def test_malformed_workflow_config_is_rejected(tmp_path: Path, section: str) -> None:
    with pytest.raises(ValueError, match="workflow"):
        load_config(_minimal_config(tmp_path, section))


def test_empty_workflow_section_uses_default(tmp_path: Path) -> None:
    config = load_config(_minimal_config(tmp_path, "workflow:\n"))

    assert config.workflow.preview_before_render is False
