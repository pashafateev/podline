"""`pod init` finding, asking for, and remembering an existing data folder."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from podline import cli as cli_module
from podline.cli import app
from podline.config import load_config
from podline.db import connect, initialize_database

runner = CliRunner()


@pytest.fixture
def home(monkeypatch, tmp_path: Path) -> Path:
    home = tmp_path / "home"
    elsewhere = tmp_path / "elsewhere"
    home.mkdir()
    elsewhere.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(elsewhere)
    monkeypatch.setattr(cli_module, "_is_interactive", lambda: True)
    return home


def _data_folder(folder: Path, *, sessions: int = 1) -> Path:
    (folder / "state").mkdir(parents=True)
    (folder / "config.yaml").write_text("polling: {interval_seconds: 77}\n")
    db_file = str(folder / "state" / "state.db")
    initialize_database(db_file)
    with connect(db_file) as connection:
        for index in range(sessions):
            columns = {
                row["name"]: f"value-{index}"
                for row in connection.execute("PRAGMA table_info(sessions)")
                if row["notnull"] or row["pk"]
            }
            connection.execute(
                f"INSERT INTO sessions ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' * len(columns))})",
                list(columns.values()),
            )
        connection.commit()
    return folder.resolve()


def _assert_uses(folder: Path) -> None:
    config = load_config()
    assert config.runtime_home == folder
    assert config.polling.interval_seconds == 77


def test_init_remembers_the_folder_it_is_given(home: Path, tmp_path: Path) -> None:
    data = _data_folder(tmp_path / "my data")

    result = runner.invoke(app, ["init"], input=f"{data}\n")

    assert result.exit_code == 0, result.output
    _assert_uses(data)
    assert not (home / "podline").exists()


def test_init_starts_fresh_on_a_blank_answer(home: Path) -> None:
    result = runner.invoke(app, ["init"], input="\n")

    assert result.exit_code == 0, result.output
    assert (home / "podline" / "state" / "state.db").is_file()


def test_init_asks_again_after_a_folder_without_podline_data(
    home: Path, tmp_path: Path
) -> None:
    data = _data_folder(tmp_path / "data")
    (tmp_path / "wrong").mkdir()

    result = runner.invoke(app, ["init"], input=f"{tmp_path / 'wrong'}\n{data}\n")

    assert result.exit_code == 0, result.output
    assert "No Podline data" in result.output
    _assert_uses(data)


def test_init_offers_the_current_folder(home: Path, monkeypatch, tmp_path: Path) -> None:
    data = _data_folder(tmp_path / "checkout")
    monkeypatch.chdir(data)

    result = runner.invoke(app, ["init"], input="y\n")

    assert result.exit_code == 0, result.output
    _assert_uses(data)


def test_init_still_asks_when_the_default_database_is_empty(
    home: Path, tmp_path: Path
) -> None:
    data = _data_folder(tmp_path / "data")
    assert runner.invoke(app, ["list"]).exit_code == 0  # creates an empty database

    result = runner.invoke(app, ["init"], input=f"{data}\n")

    assert result.exit_code == 0, result.output
    _assert_uses(data)


@pytest.mark.parametrize("existing", ["config", "sessions", "remembered"])
def test_init_does_not_ask_once_set_up(
    home: Path, tmp_path: Path, existing: str
) -> None:
    if existing == "remembered":
        data = _data_folder(tmp_path / "data")
        assert runner.invoke(app, ["init", "--use", str(data)]).exit_code == 0
    else:
        data = _data_folder(home / "podline", sessions=int(existing == "sessions"))
        if existing == "sessions":
            (data / "config.yaml").unlink()

    result = runner.invoke(app, ["init"], input="")

    assert result.exit_code == 0, result.output
    assert load_config().runtime_home.resolve() == data


def test_init_never_asks_without_a_terminal(home: Path, monkeypatch) -> None:
    monkeypatch.setattr(cli_module, "_is_interactive", lambda: False)

    result = runner.invoke(app, ["init"], input="")

    assert result.exit_code == 0, result.output
    assert (home / "podline" / "state" / "state.db").is_file()


def test_init_use_rejects_a_folder_without_data(home: Path, tmp_path: Path) -> None:
    result = runner.invoke(app, ["init", "--use", str(tmp_path / "elsewhere")])

    assert result.exit_code == 2
    assert "No Podline data" in result.output
    assert not (home / ".config").exists()


def test_init_use_refuses_when_a_user_config_would_override_it(
    home: Path, tmp_path: Path
) -> None:
    data = _data_folder(tmp_path / "data")
    user = home / ".config" / "podline"
    user.mkdir(parents=True)
    (user / "config.yaml").write_text("polling: {interval_seconds: 5}\n")

    result = runner.invoke(app, ["init", "--use", str(data)])

    assert result.exit_code == 2
    assert not (user / "data-folder").exists()


def test_missing_remembered_folder_stops_instead_of_starting_empty(
    home: Path, tmp_path: Path
) -> None:
    data = _data_folder(tmp_path / "data")
    assert runner.invoke(app, ["init", "--use", str(data)]).exit_code == 0
    data.rename(tmp_path / "unplugged")

    result = runner.invoke(app, ["list"])

    assert result.exit_code == 2
    assert not data.exists()
    assert not (home / "podline").exists()


def test_commands_announce_a_new_database_once(home: Path) -> None:
    first = runner.invoke(app, ["list"])
    second = runner.invoke(app, ["list"])

    assert "Created a new, empty database" in first.output
    assert "pod init" in first.output
    assert "Created a new" not in second.output


@pytest.mark.parametrize("saved", ["", "  \n", ".", "relative/folder"])
def test_damaged_saved_folder_never_selects_the_current_folder(
    home: Path, monkeypatch, tmp_path: Path, saved: str
) -> None:
    current = _data_folder(tmp_path / "current")
    _data_folder(current / "relative" / "folder")
    monkeypatch.chdir(current)
    db_file = current / "state" / "state.db"
    before = db_file.read_bytes()
    marker = home / ".config" / "podline" / "data-folder"
    marker.parent.mkdir(parents=True)
    marker.write_text(saved)

    result = runner.invoke(app, ["reset-db", "--yes"])

    assert result.exit_code == 2, result.output
    assert db_file.read_bytes() == before


@pytest.mark.parametrize("name", ["config.yaml", "config.local.yaml"])
def test_failed_init_use_keeps_the_previous_folder(
    home: Path, tmp_path: Path, name: str
) -> None:
    good = _data_folder(tmp_path / "good")
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / name).write_text('auphonic: "unclosed\n')
    assert runner.invoke(app, ["init", "--use", str(good)]).exit_code == 0

    result = runner.invoke(app, ["init", "--use", str(bad)])

    assert result.exit_code == 2
    _assert_uses(good)
