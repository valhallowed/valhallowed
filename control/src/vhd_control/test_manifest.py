import shutil
from pathlib import Path

import pytest

from vhd_control.manifest import Backups, Commands, InvalidSettings, Limits, Settings, Updates, World, load
from vhd_control.schemas import _ecma
from vhd_control.test_daemon import DEFAULT_LIMITS, REPO, SCHEMAS
from vhd_control.test_reconcile import BACKUPS, COMMANDS, UPDATES

EXAMPLES = REPO / "schema" / "examples"


def install(tmp_path: Path, manifest: str, secrets: str | None = None) -> Path:
    shutil.copy(EXAMPLES / manifest, tmp_path / "manifest.toml")
    if secrets is not None:
        shutil.copy(EXAMPLES / secrets, tmp_path / "secrets.toml")
    return tmp_path


def test_one_world_takes_every_default_from_the_schema(tmp_path: Path) -> None:
    settings = load(install(tmp_path, "valid/manifest-one-world.toml"), SCHEMAS)
    assert settings == Settings(
        worlds=(World("Meadowfold", 2456, None, DEFAULT_LIMITS),),
        web_map_port=8456,
        backups=BACKUPS,
        updates=UPDATES,
        commands=COMMANDS,
    )


def test_backups_and_updates_take_their_units_from_the_manifest(tmp_path: Path) -> None:
    settings = load(install(tmp_path, "valid/manifest-backups-and-updates.toml"), SCHEMAS)
    assert settings.backups == Backups(path="/srv/vhd-backups", every_s=1800, keep=48, keep_daily=30)
    assert settings.updates == Updates(policy="at-start", every_s=3600)


def test_commands_are_off_and_take_their_bounds_from_the_schema(tmp_path: Path) -> None:
    settings = load(install(tmp_path, "valid/manifest-one-world.toml"), SCHEMAS)
    assert settings.commands == Commands(
        enabled=False, world_per_minute=60, player_per_minute=10, expire_after_s=60, teleport=False
    )


def test_commands_take_their_overrides_from_the_manifest(tmp_path: Path) -> None:
    settings = load(install(tmp_path, "valid/manifest-commands.toml"), SCHEMAS)
    assert settings.commands == Commands(
        enabled=True, world_per_minute=120, player_per_minute=6, expire_after_s=300, teleport=True
    )


def write_commands(tmp_path: Path, lines: str) -> None:
    (tmp_path / "manifest.toml").write_text(f"schema = 1\n\n[world.Meadowfold]\n\n[commands]\n{lines}\n")


@pytest.mark.parametrize("value", ["61m", "2h", "1d"])
def test_a_command_expiry_outside_its_range_is_refused_whole(tmp_path: Path, value: str) -> None:
    write_commands(tmp_path, f'expire_after = "{value}"')
    refusal = rf"^manifest\.toml at commands/expire_after: '{value}' is outside 1m to 1h$"
    with pytest.raises(InvalidSettings, match=refusal):
        load(tmp_path, SCHEMAS)


def test_a_player_rate_may_equal_the_world_budget_but_not_exceed_it(tmp_path: Path) -> None:
    write_commands(tmp_path, "world_per_minute = 10\nplayer_per_minute = 10")
    assert load(tmp_path, SCHEMAS).commands.player_per_minute == 10
    write_commands(tmp_path, "world_per_minute = 10\nplayer_per_minute = 11")
    with pytest.raises(InvalidSettings, match=r"^manifest\.toml at commands/player_per_minute: 11 is above .*, 10$"):
        load(tmp_path, SCHEMAS)


def test_a_world_budget_under_the_player_default_needs_a_player_rate(tmp_path: Path) -> None:
    write_commands(tmp_path, "world_per_minute = 5")
    with pytest.raises(InvalidSettings, match=r"^manifest\.toml at commands/player_per_minute: 10 is above .*, 5$"):
        load(tmp_path, SCHEMAS)


@pytest.mark.parametrize(
    ("table", "value", "refusal"),
    [
        ("backups", "4m", r"backups/every: '4m' is outside 5m to 1d"),
        ("updates", "2d", r"updates/every: '2d' is outside 5m to 1d"),
    ],
)
def test_a_duration_outside_its_range_is_refused(tmp_path: Path, table: str, value: str, refusal: str) -> None:
    (tmp_path / "manifest.toml").write_text(f'schema = 1\n\n[world.Meadowfold]\n\n[{table}]\nevery = "{value}"\n')
    with pytest.raises(InvalidSettings, match=rf"^manifest\.toml at {refusal}$"):
        load(tmp_path, SCHEMAS)


def test_a_world_takes_its_own_limits_and_another_the_defaults(tmp_path: Path) -> None:
    (tmp_path / "manifest.toml").write_text(
        'schema = 1\n\n[world.Meadowfold]\nport = 2456\nmemory = "8GiB"\ncpus = 3\n\n'
        '[world.Ashwake]\nport = 2459\nmemory = "3072MiB"\n'
    )
    limits = {world.name: world.limits for world in load(tmp_path, SCHEMAS).worlds}
    assert limits == {
        "Meadowfold": Limits(memory_b=8 * 2**30, cpus=3),
        "Ashwake": Limits(memory_b=3 * 2**30, cpus=DEFAULT_LIMITS.cpus),
    }


def test_the_limit_descriptions_state_the_bounds_the_schema_holds() -> None:
    keys = SCHEMAS.document("schema/manifest.schema.json")["$defs"]["world"]["properties"]
    low, high = (keys["memory"]["x-bytes"][bound] // 2**30 for bound in ("minimum", "maximum"))
    assert f"from {low}GiB to {high}GiB" in keys["memory"]["description"]
    assert f"from {keys['cpus']['minimum']} to {keys['cpus']['maximum']}" in keys["cpus"]["description"]


def test_a_world_takes_the_most_and_the_least_the_schema_states(tmp_path: Path) -> None:
    settings = load(install(tmp_path, "valid/manifest-world-limits.toml"), SCHEMAS)
    assert [world.limits for world in settings.worlds] == [
        Limits(memory_b=3 * 2**30, cpus=1),
        Limits(memory_b=1024 * 2**30, cpus=64),
    ]


# The schema cannot express the memory range, so it has no invalid example; the control plane enforces it.
@pytest.mark.parametrize(
    ("memory", "refusal"),
    [
        ("2048MiB", r"'2048MiB' is outside 3GiB to 1024GiB"),
        ("2GiB", r"'2GiB' is outside 3GiB to 1024GiB"),
        ("1025GiB", r"'1025GiB' is outside 3GiB to 1024GiB"),
        ("2000000MiB", r"'2000000MiB' is outside 3GiB to 1024GiB"),
    ],
)
def test_a_memory_outside_its_range_is_refused_whole(tmp_path: Path, memory: str, refusal: str) -> None:
    (tmp_path / "manifest.toml").write_text(
        "schema = 1\n\n[world.Meadowfold]\nport = 2456\ncpus = 3\n\n"
        f'[world.Ashwake]\nport = 2459\nmemory = "{memory}"\n'
    )
    with pytest.raises(InvalidSettings, match=rf"^manifest\.toml at world/Ashwake/memory: {refusal}$"):
        load(tmp_path, SCHEMAS)


@pytest.mark.parametrize("line", ["cpus = 0", "cpus = 65", "cpus = 1.5", 'memory = "6GB"'])
def test_a_limit_the_schema_refuses_is_refused_whole(tmp_path: Path, line: str) -> None:
    (tmp_path / "manifest.toml").write_text(f"schema = 1\n\n[world.Meadowfold]\n{line}\n")
    with pytest.raises(InvalidSettings, match=r"^manifest\.toml at world/Meadowfold/(cpus|memory): "):
        load(tmp_path, SCHEMAS)


def test_secrets_reach_their_world(tmp_path: Path) -> None:
    settings = load(install(tmp_path, "valid/manifest-one-world.toml", "valid/secrets-one-world.toml"), SCHEMAS)
    assert settings.worlds == (World("Meadowfold", 2456, "hearth-and-horn", DEFAULT_LIMITS),)


def test_worlds_sort_by_name(tmp_path: Path) -> None:
    settings = load(install(tmp_path, "valid/manifest-two-worlds.toml"), SCHEMAS)
    assert [w.name for w in settings.worlds] == ["Ashwake", "Meadowfold"]
    assert [w.port for w in settings.worlds] == [2459, 2456]


def test_a_manifest_that_breaks_its_schema_is_refused(tmp_path: Path) -> None:
    with pytest.raises(InvalidSettings, match=r"manifest\.toml at world/Meadowfold: .*'prot' was unexpected"):
        load(install(tmp_path, "invalid/manifest-unknown-key.toml"), SCHEMAS)


def test_secrets_that_break_their_schema_are_refused(tmp_path: Path) -> None:
    with pytest.raises(InvalidSettings, match=r"secrets\.toml at world/Meadowfold/password: breaks minLength 5"):
        load(install(tmp_path, "valid/manifest-one-world.toml", "invalid/secrets-short-password.toml"), SCHEMAS)


@pytest.mark.parametrize("value", ['"horn"', "12345"])
def test_a_refused_secret_never_appears_in_the_refusal(tmp_path: Path, value: str) -> None:
    root = install(tmp_path, "valid/manifest-one-world.toml")
    (root / "secrets.toml").write_text(f"schema = 1\n\n[world.Meadowfold]\npassword = {value}\n")
    with pytest.raises(InvalidSettings) as refused:
        load(root, SCHEMAS)
    assert value.strip('"') not in str(refused.value)


def test_secrets_for_a_world_the_manifest_lacks_are_refused(tmp_path: Path) -> None:
    root = install(tmp_path, "valid/manifest-one-world.toml")
    (root / "secrets.toml").write_text('schema = 1\n\n[world.Ashwake]\npassword = "hearth-and-horn"\n')
    with pytest.raises(InvalidSettings, match=r"'Ashwake', which manifest\.toml does not"):
        load(root, SCHEMAS)


def test_unreadable_toml_names_the_file(tmp_path: Path) -> None:
    (tmp_path / "manifest.toml").write_text("schema = \n")
    with pytest.raises(InvalidSettings, match=r"^manifest\.toml: "):
        load(tmp_path, SCHEMAS)


def test_a_missing_manifest_is_refused(tmp_path: Path) -> None:
    with pytest.raises(InvalidSettings, match=r"^manifest\.toml: "):
        load(tmp_path, SCHEMAS)


@pytest.mark.parametrize("path", ["./backups", "backups/", "backups//"])
def test_a_backups_path_is_normalized_so_one_folder_has_one_name(tmp_path: Path, path: str) -> None:
    (tmp_path / "manifest.toml").write_text(f'schema = 1\n\n[world.Meadowfold]\n\n[backups]\npath = "{path}"\n')
    assert load(tmp_path, SCHEMAS).backups.path == "backups"


def test_a_world_name_ending_in_a_newline_is_refused(tmp_path: Path) -> None:
    """The schema's $ is the end of the name: Python's would also match before a final newline."""
    (tmp_path / "manifest.toml").write_text('schema = 1\n\n[world."Meadowfold\\n"]\n')
    with pytest.raises(InvalidSettings, match="does not match"):
        load(tmp_path, SCHEMAS)


@pytest.mark.parametrize(
    ("pattern", "python"),
    [
        ("^a$", "^a\\Z"),
        ("^/(?:x(?:/|$))+$", "^/(?:x(?:/|\\Z))+\\Z"),
        ("^[$]$", "^[$]\\Z"),
        ("^\\$$", "^\\$\\Z"),
        ("[<>]", "[<>]"),
        ("^[]$]$", "^[]$]\\Z"),
        ("^[^]$]$", "^[^]$]\\Z"),
        ("^[^]x$]$", "^[^]x$]\\Z"),
        ("[$", "[$"),
        ("[^", "[^"),
    ],
)
def test_a_pattern_s_dollar_outside_a_class_and_unescaped_is_the_end_of_the_string(pattern: str, python: str) -> None:
    assert _ecma(pattern) == python
