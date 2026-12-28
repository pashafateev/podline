from pathlib import Path
from types import SimpleNamespace

import pytest

from podline import cli
from podline.config import load_config
from podline.finalize import FinalizeError

from test_config import _minimal_config


@pytest.fixture
def config(tmp_path):
    return SimpleNamespace(
        paths=SimpleNamespace(
            cubase_projects_root=tmp_path / "Cubase projects",
            deliverables_root=tmp_path / "deliverables",
        )
    )


def export(directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.touch()
    return path


def test_cubase_root_is_optional(tmp_path):
    assert load_config(_minimal_config(tmp_path)).paths.cubase_projects_root is None


def test_cubase_root_expands_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    config_file = _minimal_config(tmp_path)
    config_file.write_text(
        config_file.read_text().replace(
            "  deliverables_root: /tmp/deliverables\n",
            "  deliverables_root: /tmp/deliverables\n"
            "  cubase_projects_root: ~/Cubase/Projects\n",
        )
    )

    assert load_config(config_file).paths.cubase_projects_root == (
        tmp_path / "Cubase" / "Projects"
    )


def test_episode_shortcut_resolves_requested_project_only(config):
    mixdown = config.paths.cubase_projects_root / "ep52" / "Mixdown"
    master = export(mixdown, "ep52.mp3")
    export(mixdown, "notes.txt")
    export(mixdown, "alternate.m4a")
    export(config.paths.cubase_projects_root / "ep53" / "Mixdown", "ep53.mp3")

    assert cli._resolve_finalize_master(config, Path("ep52")) == master


@pytest.mark.parametrize("names", [[], ["alternate.wav"], ["alternate.wav", "alt mix.AIF"]])
def test_missing_export_error_names_expected_path_and_choices(config, names):
    mixdown = config.paths.cubase_projects_root / "ep52" / "Mixdown"
    others = [export(mixdown, name) for name in names]

    with pytest.raises(FinalizeError) as error:
        cli._resolve_finalize_master(config, Path("ep52"))

    assert str(mixdown / "ep52.mp3") in str(error.value)
    for path in others:
        assert str(path) in str(error.value)


def test_two_exports_with_the_episode_name_need_an_explicit_choice(config):
    mixdown = config.paths.cubase_projects_root / "ep52" / "Mixdown"
    first = export(mixdown, "ep52.mp3")
    second = export(mixdown, "ep52.wav")

    with pytest.raises(FinalizeError) as error:
        cli._resolve_finalize_master(config, Path("ep52"))

    assert str(first) in str(error.value) and str(second) in str(error.value)


def test_workspace_master_still_resolves_when_cubase_export_is_missing(config, tmp_path):
    workspace = tmp_path / "workspace"
    master = export(workspace, "sexdrunks_ep52_master.mp3")

    assert (
        cli._resolve_finalize_master(config, Path("ep52"), workspace_dir=workspace)
        == master
    )


def test_shortcut_without_root_uses_existing_lookup(tmp_path):
    config = SimpleNamespace(
        paths=SimpleNamespace(
            cubase_projects_root=None, deliverables_root=tmp_path / "deliverables"
        )
    )
    workspace = tmp_path / "workspace"
    master = export(workspace, "sexdrunks_ep52_master.mp3")

    assert (
        cli._resolve_finalize_master(config, Path("ep52"), workspace_dir=workspace)
        == master
    )
    # Unmatched shortcuts keep the old behaviour: the value is returned as given.
    assert cli._resolve_finalize_master(config, Path("ep99"), workspace_dir=workspace) == Path("ep99")


def test_episode_shortcut_resolves_when_run_from_the_projects_root(config, monkeypatch):
    root = config.paths.cubase_projects_root
    master = export(root / "ep52" / "Mixdown", "ep52.wav")
    monkeypatch.chdir(root)

    assert cli._resolve_finalize_master(config, Path("ep52")) == master
