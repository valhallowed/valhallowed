import json
import os
import shutil
import threading
from pathlib import Path

import pytest

from vhd_control.daemon import WAITS_FOR_APPLY, WAITS_FOR_EMPTY, ActionRefused, Daemon
from vhd_control.hostcheck import Reading
from vhd_control.manifest import Limits, load, parse_memory
from vhd_control.naming import child_id
from vhd_control.reconcile import reconcile
from vhd_control.schemas import Schemas
from vhd_control.status import StatusBook
from vhd_control.store import Store

REPO = Path(__file__).resolve().parents[3]
SCHEMAS = Schemas(REPO)
MEADOWFOLD = child_id("Meadowfold")
ASHWAKE = child_id("Ashwake")
_LIMIT_KEYS = SCHEMAS.document("schema/manifest.schema.json")["$defs"]["world"]["properties"]
_MEMORY = parse_memory(_LIMIT_KEYS["memory"]["default"])
assert _MEMORY is not None
# The manifest schema's defaults, which no test names: each reads them from the schema's own default.
DEFAULT_LIMITS = Limits(memory_b=_MEMORY, cpus=_LIMIT_KEYS["cpus"]["default"])
TWO_WORLDS = "schema = 1\n\n[world.Meadowfold]\nport = 2456\n\n[world.Ashwake]\nport = 2459\n"


class Install:
    """An install folder and its generations volume, as vhd apply leaves them."""

    def __init__(self, root: Path) -> None:
        self.folder = root / "install"
        self.volume = root / "generations"
        self.folder.mkdir()
        self.volume.mkdir()
        self.store = Store(self.volume)
        self.clock = 0.0
        self.book = StatusBook(lambda: self.clock)
        self.edits = 0
        # A host with room for everything, until a test says it has less.
        self.host = Reading(memory_b=2**50, cpus=1024)
        self.write(TWO_WORLDS)
        self.apply()
        self.daemon = Daemon(self.folder, self.store, SCHEMAS, self.book, lambda: self.host)

    def write(self, manifest: str, secrets: str | None = None) -> None:
        """Edit the files, moving their modification times as an edit a second later would."""
        self.edits += 1
        files = {"manifest.toml": manifest} if secrets is None else {"manifest.toml": manifest, "secrets.toml": secrets}
        for name, text in files.items():
            path = self.folder / name
            path.write_text(text)
            os.utime(path, ns=(0, self.edits * 1_000_000_000))

    def apply(self, services: bool = True) -> None:
        """What vhd apply does to the volume: hand every child its documents, record the ports and
        the services. Without services, what a release before the data layer left."""
        with self.store.locked():
            state = self.store.load()
            generation = reconcile(load(self.folder, SCHEMAS), state.generation)
            for cid, child in generation.children.items():
                self.store.hand(state, cid, child, generation.number)
            if services:
                for service in generation.services.values():
                    self.store.serve(state, service, generation.number)
                state.services_applied = {name: service.port for name, service in generation.services.items()}
                state.mounts_applied = {name: service.mounts for name, service in generation.services.items()}
            state.generation = generation
            state.applied = {cid: child.port for cid, child in generation.children.items()}
            state.backups_applied = generation.backups
            state.limits_applied = dict(generation.limits)
            self.store.save(state)

    def pending(self, world: str) -> dict[str, object] | None:
        """What status says the world's newer generation waits for."""
        status = self.daemon.status()
        assert status is not None
        pending: dict[str, object] | None = status["worlds"][world].get("pending")
        return pending

    def disk(self, world: str, **bytes_b: int) -> None:
        """The world's runtime reports its disks: their free bytes and the reserve it keeps."""
        self.book.record({"contract": 1, "generation": 1, "world": world, "state": "running", "disk": dict(bytes_b)})

    def players(self, world: str, players: int) -> None:
        self.book.record({"contract": 1, "generation": 1, "world": world, "state": "running", "players": players})

    def handed(self, cid: str) -> tuple[int, str | None]:
        """What the world's container reads: the documents for the port it was created with."""
        applied = self.store.load().applied
        assert applied is not None
        directory = self.store.directory(cid, applied[cid])
        document = json.loads((directory / "generation.json").read_text())
        secrets = json.loads((directory / "secrets.json").read_text())
        return document["generation"], secrets.get("password")


@pytest.fixture
def install(tmp_path: Path) -> Install:
    return Install(tmp_path)


PASSWORD = 'schema = 1\n\n[world.Meadowfold]\npassword = "hearth-and-horn"\n'


def test_nothing_changed_hands_nothing(install: Install) -> None:
    before = install.handed(MEADOWFOLD)
    install.daemon.step()
    assert install.handed(MEADOWFOLD) == before
    assert install.pending("Meadowfold") is None


def test_a_restart_reaches_an_empty_world(install: Install) -> None:
    install.players("Meadowfold", 0)
    install.daemon.step()
    install.write(TWO_WORLDS, PASSWORD)
    install.daemon.step()
    assert install.handed(MEADOWFOLD) == (2, "hearth-and-horn")


def test_a_restart_waits_while_players_are_online(install: Install) -> None:
    install.players("Meadowfold", 2)
    install.daemon.step()
    install.write(TWO_WORLDS, PASSWORD)
    install.daemon.step()
    assert install.handed(MEADOWFOLD) == (1, None)
    assert install.pending("Meadowfold") == {"generation": 2, "waits_for": WAITS_FOR_EMPTY}

    install.players("Meadowfold", 0)
    install.daemon.step()
    assert install.handed(MEADOWFOLD) == (2, "hearth-and-horn")
    assert install.pending("Meadowfold") is None


def test_a_restart_waits_while_status_cannot_vouch_for_the_world(install: Install) -> None:
    install.daemon.step()
    install.write(TWO_WORLDS, PASSWORD)
    install.daemon.step()
    assert install.pending("Meadowfold") == {"generation": 2, "waits_for": WAITS_FOR_EMPTY}


def test_another_world_takes_the_new_number_without_a_restart(install: Install) -> None:
    install.players("Meadowfold", 0)
    install.players("Ashwake", 3)
    install.write(TWO_WORLDS, PASSWORD)
    install.daemon.step()
    assert install.handed(ASHWAKE) == (2, None)


def test_a_new_port_waits_for_vhd_apply(install: Install) -> None:
    install.players("Meadowfold", 0)
    install.write(TWO_WORLDS.replace("2456", "2462"))
    install.daemon.step()
    assert install.handed(MEADOWFOLD) == (1, None)
    assert install.pending("Meadowfold") == {"generation": 2, "waits_for": WAITS_FOR_APPLY}


@pytest.mark.parametrize("change", ['memory = "8GiB"', "cpus = 3"])
def test_a_new_resource_limit_waits_for_vhd_apply_for_its_world_alone(install: Install, change: str) -> None:
    install.players("Meadowfold", 0)
    install.players("Ashwake", 0)
    install.write(TWO_WORLDS.replace("port = 2456", f"port = 2456\n{change}"))
    install.daemon.step()
    assert install.handed(MEADOWFOLD) == (1, None)
    assert install.pending("Meadowfold") == {"generation": 2, "waits_for": WAITS_FOR_APPLY}
    assert install.pending("Ashwake") is None
    assert install.handed(ASHWAKE) == (2, None)

    install.apply()
    install.daemon.step()
    assert install.pending("Meadowfold") is None
    assert install.handed(MEADOWFOLD) == (2, None)


def test_a_resource_limit_waits_for_vhd_apply_even_with_players_online(install: Install) -> None:
    install.players("Meadowfold", 2)
    install.write(TWO_WORLDS.replace("port = 2456", 'port = 2456\nmemory = "8GiB"'))
    install.daemon.step()
    assert install.pending("Meadowfold") == {"generation": 2, "waits_for": WAITS_FOR_APPLY}


def test_an_install_applied_before_limits_waits_for_vhd_apply_for_every_world(install: Install) -> None:
    with install.store.locked():
        state = install.store.load()
        state.limits_applied = None
        install.store.save(state)
    install.daemon.step()
    assert install.pending("Meadowfold") == {"generation": 1, "waits_for": WAITS_FOR_APPLY}
    assert install.pending("Ashwake") == {"generation": 1, "waits_for": WAITS_FOR_APPLY}


def shortfalls(install: Install) -> list[dict[str, object]]:
    """What status says the host lacks, checked against the control status contract."""
    status = install.daemon.status()
    assert status is not None
    assert SCHEMAS.problem("contracts/control.status.schema.json", status) is None
    found: list[dict[str, object]] = status.get("shortfalls", [])
    return found


def test_a_host_with_room_for_the_limits_has_no_shortfall(install: Install) -> None:
    install.daemon.step()
    assert shortfalls(install) == []


def test_the_limits_added_up_beyond_the_host_are_named_and_stop_no_world(install: Install) -> None:
    install.host = Reading(memory_b=2 * DEFAULT_LIMITS.memory_b - 1, cpus=2 * DEFAULT_LIMITS.cpus - 1)
    install.players("Meadowfold", 0)
    install.daemon.step()
    assert shortfalls(install) == [
        {"kind": "memory", "asked": 2 * DEFAULT_LIMITS.memory_b, "has": 2 * DEFAULT_LIMITS.memory_b - 1},
        {"kind": "cpus", "asked": 2 * DEFAULT_LIMITS.cpus, "has": 2 * DEFAULT_LIMITS.cpus - 1},
    ]
    assert install.pending("Meadowfold") is None
    assert install.handed(MEADOWFOLD) == (1, None)


def test_a_limit_that_waits_for_vhd_apply_already_counts(install: Install) -> None:
    install.host = Reading(memory_b=2 * DEFAULT_LIMITS.memory_b, cpus=1024)
    install.daemon.step()
    assert shortfalls(install) == []

    install.write(
        TWO_WORLDS.replace("port = 2456", f'port = 2456\nmemory = "{DEFAULT_LIMITS.memory_b // 2**30 + 1}GiB"')
    )
    install.daemon.step()
    assert install.pending("Meadowfold") == {"generation": 2, "waits_for": WAITS_FOR_APPLY}
    assert [found["kind"] for found in shortfalls(install)] == ["memory"]


def test_a_shortfall_clears_once_the_manifest_asks_for_less(install: Install) -> None:
    install.host = Reading(memory_b=2 * DEFAULT_LIMITS.memory_b - 1, cpus=1024)
    install.daemon.step()
    assert [found["kind"] for found in shortfalls(install)] == ["memory"]

    smaller = TWO_WORLDS.replace("port = 2456", 'port = 2456\nmemory = "3GiB"').replace(
        "port = 2459", 'port = 2459\nmemory = "3GiB"'
    )
    install.write(smaller)
    install.daemon.step()
    assert shortfalls(install) == []


def test_a_world_reporting_its_disks_short_is_named_per_disk_and_the_others_are_not(install: Install) -> None:
    install.disk("Meadowfold", data_free_b=2**30 - 1, data_reserve_b=2**30, backups_free_b=100, backups_reserve_b=2**31)
    install.disk("Ashwake", data_free_b=2**30, data_reserve_b=2**30, backups_free_b=2**40, backups_reserve_b=2**30)
    assert shortfalls(install) == [
        {"kind": "disk", "world": "Meadowfold", "holds": "data", "asked": 2**30, "has": 2**30 - 1},
        {"kind": "disk", "world": "Meadowfold", "holds": "backups", "asked": 2**31, "has": 100},
    ]
    install.disk("Meadowfold", data_free_b=2**30, data_reserve_b=2**30, backups_free_b=2**31, backups_reserve_b=2**31)
    assert shortfalls(install) == []


def test_a_world_with_no_current_reading_has_no_disk_warning(install: Install) -> None:
    # Ashwake has not reported, and Meadowfold reported a disk and then went silent.
    install.disk("Meadowfold", data_free_b=0, data_reserve_b=1, backups_free_b=0, backups_reserve_b=1)
    assert len(shortfalls(install)) == 2
    install.clock += 16
    assert shortfalls(install) == []
    # Reporting again, but of one disk alone.
    install.disk("Meadowfold", backups_free_b=0, backups_reserve_b=1)
    assert [found["holds"] for found in shortfalls(install)] == ["backups"]


def test_a_world_whose_runtime_names_no_reserve_has_no_disk_warning(install: Install) -> None:
    install.disk("Meadowfold", data_free_b=0, backups_free_b=0)
    assert shortfalls(install) == []


def test_a_backups_change_reaches_a_world_with_players_online(install: Install) -> None:
    install.players("Meadowfold", 2)
    install.write(TWO_WORLDS + '\n[backups]\nkeep = 48\n\n[updates]\npolicy = "at-start"\n')
    install.daemon.step()
    assert install.handed(MEADOWFOLD) == (2, None)
    assert install.pending("Meadowfold") is None


def test_a_new_backups_folder_waits_for_vhd_apply(install: Install) -> None:
    install.players("Meadowfold", 0)
    install.write(TWO_WORLDS + '\n[backups]\npath = "/srv/backups"\n')
    install.daemon.step()
    assert install.handed(MEADOWFOLD) == (1, None)
    assert install.pending("Meadowfold") == {"generation": 2, "waits_for": WAITS_FOR_APPLY}
    assert install.pending("Ashwake") == {"generation": 2, "waits_for": WAITS_FOR_APPLY}


def test_a_refused_manifest_keeps_the_last_good_generation(install: Install) -> None:
    install.daemon.step()
    install.write("schema = 1\n\n[world.Meadowfold]\nprot = 2456\n")
    install.daemon.step()
    assert install.daemon.refused is not None
    assert "'prot' was unexpected" in install.daemon.refused
    assert install.handed(MEADOWFOLD) == (1, None)


def test_overlapping_ports_are_refused_and_change_nothing(install: Install) -> None:
    install.daemon.step()
    install.write(TWO_WORLDS.replace("2459", "2457"))
    install.daemon.step()
    assert install.daemon.refused is not None
    assert "share ports" in install.daemon.refused
    generation = install.store.load().generation
    assert generation is not None
    assert generation.number == 1


def test_a_world_the_manifest_dropped_shows_as_removed_until_vhd_apply(install: Install) -> None:
    install.write("schema = 1\n\n[world.Meadowfold]\nport = 2456\n")
    install.daemon.step()

    status = install.daemon.status()
    assert status is not None
    assert SCHEMAS.problem("contracts/control.status.schema.json", status) is None
    assert status["worlds"]["Ashwake"] == {
        "state": "unknown",
        "published": 1,
        "removed": True,
        "pending": {"generation": 2, "waits_for": WAITS_FOR_APPLY},
    }
    assert install.daemon.worlds() == {"Meadowfold", "Ashwake"}


def test_a_failed_pass_does_not_end_the_control_plane(install: Install, monkeypatch: pytest.MonkeyPatch) -> None:
    stop = threading.Event()
    passes: list[int] = []

    def step() -> None:
        passes.append(1)
        if len(passes) == 1:
            raise OSError("No space left on device")
        stop.set()

    monkeypatch.setattr(install.daemon, "step", step)
    monkeypatch.setattr("vhd_control.daemon.POLL_S", 0.01)
    install.daemon.run(stop)
    assert len(passes) == 2


def test_a_manifest_refused_at_start_leaves_every_running_world_reporting(install: Install) -> None:
    install.write("schema = 1\n\n[world.Meadowfold]\nprot = 2456\n")
    daemon = Daemon(install.folder, install.store, SCHEMAS, install.book)
    daemon.step()
    assert daemon.refused is not None
    assert daemon.worlds() == {"Meadowfold", "Ashwake"}


def test_a_removed_world_keeps_its_report_so_an_empty_one_needs_no_override(install: Install) -> None:
    install.players("Ashwake", 0)
    install.write("schema = 1\n\n[world.Meadowfold]\nport = 2456\n")
    install.daemon.step()
    status = install.daemon.status()
    assert status is not None
    assert SCHEMAS.problem("contracts/control.status.schema.json", status) is None
    assert status["worlds"]["Ashwake"]["report"]["players"] == 0
    assert status["worlds"]["Ashwake"]["removed"] is True


def test_status_shows_the_last_override(install: Install) -> None:
    with install.store.locked():
        state = install.store.load()
        state.override = {"generation": 1, "worlds": {"Meadowfold": 2}}
        install.store.save(state)
    status = install.daemon.status()
    assert status is not None
    assert status["override"] == {"generation": 1, "worlds": {"Meadowfold": 2}}
    assert SCHEMAS.problem("contracts/control.status.schema.json", status) is None


def served(install: Install, name: str) -> dict[str, object]:
    document: dict[str, object] = json.loads((install.volume / name / "generation.json").read_text())
    return document


def test_a_service_takes_every_generation_at_once(install: Install) -> None:
    install.players("Meadowfold", 3)
    install.write(TWO_WORLDS + "\n[world.Emberfjord]\nport = 2462\n")
    install.daemon.step()

    # The new world waits for vhd apply, but intake already takes its telemetry.
    assert install.pending("Emberfjord") == {"generation": 2, "waits_for": WAITS_FOR_APPLY}
    assert served(install, "intake")["generation"] == 2
    assert child_id("Emberfjord") in served(install, "intake")["worlds"]  # type: ignore[operator]
    assert served(install, "database")["generation"] == 2
    status = install.daemon.status()
    assert status is not None
    assert status["services"]["intake"] == {"published": 2, "state": "unknown"}
    assert SCHEMAS.problem("contracts/control.status.schema.json", status) is None


def test_services_wait_for_vhd_apply_on_an_install_from_before_the_data_layer(tmp_path: Path) -> None:
    install = Install(tmp_path)
    shutil.rmtree(install.volume)
    install.volume.mkdir()
    install.apply(services=False)
    install.daemon.step()

    status = install.daemon.status()
    assert status is not None
    for name in ("database", "intake", "web-map"):
        pending = {"generation": 1, "waits_for": WAITS_FOR_APPLY}
        assert status["services"][name] == {"state": "unknown", "pending": pending}
        assert not (install.volume / name).exists()
    assert SCHEMAS.problem("contracts/control.status.schema.json", status) is None


def test_a_new_web_map_port_waits_for_vhd_apply(install: Install) -> None:
    install.daemon.step()
    install.write(TWO_WORLDS + "\n[web_map]\nport = 9100\n")
    install.daemon.step()

    # The web map's container still publishes the old port, so it keeps the generation it holds;
    # the services the host never reaches take the new one.
    status = install.daemon.status()
    assert status is not None
    assert status["services"]["web-map"]["pending"] == {"generation": 2, "waits_for": WAITS_FOR_APPLY}
    assert served(install, "web-map")["generation"] == 1
    assert served(install, "intake")["generation"] == 2

    install.apply()
    install.daemon.step()
    status = install.daemon.status()
    assert status is not None
    assert "pending" not in status["services"]["web-map"]
    assert served(install, "web-map")["generation"] == 2


def test_a_world_added_or_removed_changes_the_web_maps_container_and_waits_for_vhd_apply(install: Install) -> None:
    install.daemon.step()
    install.write(TWO_WORLDS + "\n[world.Emberfjord]\nport = 2462\n")
    install.daemon.step()

    status = install.daemon.status()
    assert status is not None
    assert status["services"]["web-map"]["pending"] == {"generation": 2, "waits_for": WAITS_FOR_APPLY}
    assert served(install, "web-map")["generation"] == 1
    assert served(install, "intake")["generation"] == 2

    install.apply()
    install.daemon.step()
    status = install.daemon.status()
    assert status is not None
    assert "pending" not in status["services"]["web-map"]
    assert len(served(install, "web-map")["worlds"]) == 3  # type: ignore[arg-type]

    install.write("schema = 1\n\n[world.Meadowfold]\nport = 2456\n")
    install.daemon.step()
    status = install.daemon.status()
    assert status is not None
    assert status["services"]["web-map"]["pending"] == {"generation": 3, "waits_for": WAITS_FOR_APPLY}
    assert SCHEMAS.problem("contracts/control.status.schema.json", status) is None


def test_an_install_applied_before_the_web_map_mounted_exports_waits_for_vhd_apply_for_the_web_map_alone(
    install: Install,
) -> None:
    # What a release before the mounts left: services applied, no mounts recorded, worlds present.
    with install.store.locked():
        state = install.store.load()
        state.mounts_applied = {}
        install.store.save(state)
    install.write(TWO_WORLDS + "\n[world.Emberfjord]\nport = 2462\n")
    install.daemon.step()

    status = install.daemon.status()
    assert status is not None
    assert status["services"]["web-map"]["pending"] == {"generation": 2, "waits_for": WAITS_FOR_APPLY}
    for name in ("database", "intake"):
        assert "pending" not in status["services"][name]
        assert served(install, name)["generation"] == 2
    assert served(install, "web-map")["generation"] == 1


def test_a_service_report_shows_in_status(install: Install) -> None:
    install.daemon.step()
    report = {"contract": 1, "generation": 1, "service": "intake", "state": "failing", "reason": "no database"}
    install.book.record(report)
    status = install.daemon.status()
    assert status is not None
    assert status["services"]["intake"]["state"] == "failing"
    assert status["services"]["intake"]["report"] == report
    assert status["services"]["database"]["state"] == "unknown"


BACKUP = "20261118T194011Z"


def reports(
    install: Install, world: str = "Meadowfold", *, generation: int = 1, players: int = 2, **more: object
) -> None:
    """The world's runtime reports, naming its backups."""
    report: dict[str, object] = {
        "contract": 1,
        "generation": generation,
        "world": world,
        "state": "running",
        "players": players,
        "backups": {"names": ["20261118T204012Z", BACKUP]},
    }
    install.book.record({**report, **more})


def restore_handed(install: Install, cid: str = MEADOWFOLD) -> object:
    applied = install.store.load().applied
    assert applied is not None
    document = json.loads((install.store.directory(cid, applied[cid]) / "generation.json").read_text())
    return document.get("restore")


def test_a_restore_is_handed_at_once_with_players_online_and_shows_as_waiting(install: Install) -> None:
    reports(install)
    install.daemon.step()
    kept = install.daemon.request_restore("Meadowfold", BACKUP)
    assert len(kept.id) == 32
    install.daemon.step()

    assert restore_handed(install) == {"id": kept.id, "backup": BACKUP}
    status = install.daemon.status()
    assert status is not None
    entry = status["worlds"]["Meadowfold"]
    assert entry["restore"] == {"id": kept.id, "backup": BACKUP}
    assert entry["pending"] == {"generation": 2, "waits_for": WAITS_FOR_EMPTY}
    # Another world takes the new number, and no restore.
    assert restore_handed(install, ASHWAKE) is None


def test_the_same_request_while_under_way_gets_the_same_restore(install: Install) -> None:
    reports(install)
    first = install.daemon.request_restore("Meadowfold", BACKUP)
    assert install.daemon.request_restore("Meadowfold", BACKUP) == first
    other = install.daemon.request_restore("Meadowfold", "20261118T204012Z")
    assert other.id != first.id


def test_a_finished_restore_is_dropped_and_restarts_nothing(install: Install) -> None:
    reports(install)
    kept = install.daemon.request_restore("Meadowfold", BACKUP)
    install.daemon.step()
    reports(install, generation=2, players=3, restore={"id": kept.id, "outcome": "done"})
    install.daemon.step()

    assert restore_handed(install) is None
    assert install.store.load().restores == {}
    assert install.pending("Meadowfold") is None
    # The same backup again is a new restore.
    assert install.daemon.request_restore("Meadowfold", BACKUP).id != kept.id


def test_a_restore_still_judged_is_kept(install: Install) -> None:
    reports(install)
    kept = install.daemon.request_restore("Meadowfold", BACKUP)
    install.daemon.step()
    reports(install, generation=2, restore={"id": kept.id, "outcome": "restoring"})
    install.daemon.step()
    assert restore_handed(install) == {"id": kept.id, "backup": BACKUP}


def test_a_world_the_manifest_drops_drops_its_restore(install: Install) -> None:
    reports(install, "Ashwake")
    install.daemon.request_restore("Ashwake", BACKUP)
    install.write("schema = 1\n\n[world.Meadowfold]\nport = 2456\n")
    install.daemon.step()
    assert install.store.load().restores == {}


@pytest.mark.parametrize(
    ("world", "backup", "status", "why"),
    [
        ("Hollowmere", BACKUP, 404, "runs no world Hollowmere"),
        ("Meadowfold", "20261101T000000Z", 409, "has not reported backup 20261101T000000Z"),
    ],
)
def test_a_restore_the_install_cannot_take_is_refused_and_changes_nothing(
    install: Install, world: str, backup: str, status: int, why: str
) -> None:
    reports(install)
    with pytest.raises(ActionRefused, match=why) as refused:
        install.daemon.request_restore(world, backup)
    assert refused.value.status == status
    assert install.store.load().restores == {}


def test_a_restore_for_a_runtime_that_has_not_reported_its_backups_is_refused(install: Install) -> None:
    install.players("Meadowfold", 0)
    with pytest.raises(ActionRefused, match="has not reported its backups") as refused:
        install.daemon.request_restore("Meadowfold", BACKUP)
    assert refused.value.status == 409


def test_a_restore_while_vhd_apply_holds_the_volume_is_refused_in_time(
    install: Install, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("vhd_control.daemon.ACTION_LOCK_WAIT_S", 0.2)
    reports(install)
    taken = threading.Event()
    release = threading.Event()

    def apply() -> None:
        with install.store.locked():
            taken.set()
            release.wait(10)

    holder = threading.Thread(target=apply)
    holder.start()
    taken.wait(5)
    try:
        with pytest.raises(ActionRefused, match="as while vhd apply runs") as refused:
            install.daemon.request_restore("Meadowfold", BACKUP)
    finally:
        release.set()
        holder.join()
    assert refused.value.status == 503
    assert install.store.load().restores == {}


def test_a_restore_before_any_generation_is_refused(install: Install, tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    daemon = Daemon(install.folder, Store(empty), SCHEMAS, install.book)
    with pytest.raises(ActionRefused, match="no generation yet") as refused:
        daemon.request_restore("Meadowfold", BACKUP)
    assert refused.value.status == 503


def test_a_restore_for_a_runtime_that_never_reported_says_to_wait_for_it(install: Install) -> None:
    with pytest.raises(ActionRefused, match="has not reported since the control plane started") as refused:
        install.daemon.request_restore("Meadowfold", BACKUP)
    assert refused.value.status == 409


def test_a_restore_for_a_world_with_no_container_yet_says_to_run_vhd_apply(install: Install) -> None:
    install.write(TWO_WORLDS + "\n[world.Hollowmere]\nport = 2470\n")
    install.daemon.step()
    with pytest.raises(ActionRefused, match="no container yet; run vhd apply") as refused:
        install.daemon.request_restore("Hollowmere", BACKUP)
    assert refused.value.status == 409
    assert install.store.load().restores == {}


def test_a_finished_restore_not_yet_dropped_asked_again_is_a_new_restore(install: Install) -> None:
    reports(install)
    kept = install.daemon.request_restore("Meadowfold", BACKUP)
    install.daemon.step()
    reports(install, generation=2, restore={"id": kept.id, "outcome": "done"})
    assert install.daemon.request_restore("Meadowfold", BACKUP).id != kept.id


def test_a_restore_its_runtime_acts_on_no_longer_shows_as_waiting(install: Install) -> None:
    reports(install)
    kept = install.daemon.request_restore("Meadowfold", BACKUP)
    install.daemon.step()
    reports(install, restore={"id": kept.id, "outcome": "restoring"})
    status = install.daemon.status()
    assert status is not None
    entry = status["worlds"]["Meadowfold"]
    assert entry["restore"] == {"id": kept.id, "backup": BACKUP}
    assert "pending" not in entry


def test_another_backup_replaces_the_restore_in_the_generation(install: Install) -> None:
    reports(install)
    install.daemon.request_restore("Meadowfold", BACKUP)
    install.daemon.step()
    other = install.daemon.request_restore("Meadowfold", "20261118T204012Z")
    install.daemon.step()
    assert restore_handed(install) == {"id": other.id, "backup": "20261118T204012Z"}


def test_a_restore_for_a_world_a_failed_vhd_apply_unhanded_is_kept_and_the_pass_goes_on(install: Install) -> None:
    # A vhd apply that hands a new world, then fails, takes its documents back but leaves its restore.
    reports(install, "Ashwake")
    kept = install.daemon.request_restore("Ashwake", BACKUP)
    state = install.store.load()
    del state.handed[ASHWAKE]
    install.store.save(state)
    install.daemon.step()
    assert install.store.load().restores[ASHWAKE] == kept


def test_a_restore_asked_while_a_restart_waits_is_handed_at_once_and_the_restart_follows_under_a_higher_number(
    install: Install,
) -> None:
    reports(install)
    install.write(TWO_WORLDS, PASSWORD)
    install.daemon.step()
    kept = install.daemon.request_restore("Meadowfold", BACKUP)
    install.daemon.step()

    # What the runtime runs, with the restore, under the number the restart would have had.
    assert install.handed(MEADOWFOLD) == (3, None)
    assert restore_handed(install) == {"id": kept.id, "backup": BACKUP}
    assert install.pending("Meadowfold") == {"generation": 4, "waits_for": WAITS_FOR_EMPTY}
    assert install.store.load().handed[MEADOWFOLD].number == 3
    # Another world adopts the new number in place, without the restore.
    assert install.handed(ASHWAKE) == (4, None)
    assert restore_handed(install, ASHWAKE) is None
    # So do the services.
    for name in ("database", "intake", "web-map"):
        assert served(install, name)["generation"] == 4

    install.daemon.step()
    assert install.handed(MEADOWFOLD) == (3, None)
    generation = install.store.load().generation
    assert generation is not None and generation.number == 4

    install.players("Meadowfold", 0)
    install.daemon.step()
    assert install.handed(MEADOWFOLD) == (4, "hearth-and-horn")
    assert restore_handed(install) == {"id": kept.id, "backup": BACKUP}
    # Now only the restore waits, in the runtime, which still runs the number it was handed.
    assert install.pending("Meadowfold") == {"generation": 4, "waits_for": WAITS_FOR_EMPTY}


def test_handing_a_restore_early_moves_the_number_once_and_a_restart_of_the_control_plane_keeps_it(
    install: Install,
) -> None:
    reports(install)
    install.write(TWO_WORLDS, PASSWORD)
    install.daemon.request_restore("Meadowfold", BACKUP)
    install.daemon.step()
    before = install.store.load()
    assert before.generation is not None and before.generation.number == 3

    for daemon in (install.daemon, Daemon(install.folder, install.store, SCHEMAS, install.book)):
        daemon.step()
        daemon.step()
        after = install.store.load()
        assert after.generation == before.generation and after.handed == before.handed
    assert install.handed(MEADOWFOLD) == (2, None)


def test_a_restore_asked_while_a_new_port_waits_for_vhd_apply_is_handed_at_once(install: Install) -> None:
    reports(install)
    install.write(TWO_WORLDS.replace("2456", "2462"))
    install.daemon.step()
    kept = install.daemon.request_restore("Meadowfold", BACKUP)
    install.daemon.step()

    # Into the directory of the port the container runs on, with the old port's documents.
    assert restore_handed(install) == {"id": kept.id, "backup": BACKUP}
    assert install.handed(MEADOWFOLD) == (3, None)
    assert install.store.load().handed[MEADOWFOLD].child.port == 2456
    assert install.pending("Meadowfold") == {"generation": 4, "waits_for": WAITS_FOR_APPLY}
    status = install.daemon.status()
    assert status is not None and status["worlds"]["Meadowfold"]["published"] == 3


def test_a_restore_replaced_while_a_restart_waits_is_handed_again_under_a_higher_number(install: Install) -> None:
    reports(install)
    install.write(TWO_WORLDS, PASSWORD)
    install.daemon.request_restore("Meadowfold", BACKUP)
    install.daemon.step()
    other = install.daemon.request_restore("Meadowfold", "20261118T204012Z")
    install.daemon.step()

    assert restore_handed(install) == {"id": other.id, "backup": "20261118T204012Z"}
    assert install.store.load().handed[MEADOWFOLD].number == 4
    assert install.pending("Meadowfold") == {"generation": 5, "waits_for": WAITS_FOR_EMPTY}


def test_a_restore_that_finishes_while_a_restart_waits_is_dropped_from_what_the_world_holds(install: Install) -> None:
    reports(install)
    install.write(TWO_WORLDS, PASSWORD)
    kept = install.daemon.request_restore("Meadowfold", BACKUP)
    install.daemon.step()
    reports(install, generation=3, restore={"id": kept.id, "outcome": "done"})
    install.daemon.step()

    assert restore_handed(install) is None
    assert install.store.load().restores == {}
    assert install.pending("Meadowfold") == {"generation": 5, "waits_for": WAITS_FOR_EMPTY}


def test_a_restore_still_judged_stays_in_what_the_world_holds_while_a_restart_waits(install: Install) -> None:
    reports(install)
    install.write(TWO_WORLDS, PASSWORD)
    kept = install.daemon.request_restore("Meadowfold", BACKUP)
    install.daemon.step()
    reports(install, generation=3, restore={"id": kept.id, "outcome": "restoring"})
    install.daemon.step()
    assert restore_handed(install) == {"id": kept.id, "backup": BACKUP}


def test_nothing_is_handed_early_when_the_waiting_change_alone_waits(install: Install) -> None:
    reports(install)
    install.write(TWO_WORLDS, PASSWORD)
    install.daemon.step()
    assert install.handed(MEADOWFOLD) == (1, None)
    assert install.pending("Meadowfold") == {"generation": 2, "waits_for": WAITS_FOR_EMPTY}


def test_a_restore_replaced_while_a_new_port_waits_for_vhd_apply_is_handed_again_and_the_number_moves_again(
    install: Install,
) -> None:
    reports(install)
    install.write(TWO_WORLDS.replace("2456", "2462"))
    install.daemon.step()
    install.daemon.request_restore("Meadowfold", BACKUP)
    install.daemon.step()
    assert install.store.load().handed[MEADOWFOLD].number == 3
    other = install.daemon.request_restore("Meadowfold", "20261118T204012Z")
    install.daemon.step()

    assert restore_handed(install) == {"id": other.id, "backup": "20261118T204012Z"}
    assert install.store.load().handed[MEADOWFOLD].number == 5
    assert install.pending("Meadowfold") == {"generation": 6, "waits_for": WAITS_FOR_APPLY}
    assert install.handed(ASHWAKE) == (6, None)


def test_a_world_removed_while_another_holds_an_early_document_leaves_it_as_it_is(install: Install) -> None:
    reports(install)
    install.write(TWO_WORLDS, PASSWORD)
    kept = install.daemon.request_restore("Meadowfold", BACKUP)
    install.daemon.step()
    install.write("schema = 1\n\n[world.Meadowfold]\nport = 2456\n", PASSWORD)
    install.daemon.step()

    assert restore_handed(install) == {"id": kept.id, "backup": BACKUP}
    assert install.handed(MEADOWFOLD) == (2, None)
    status = install.daemon.status()
    assert status is not None
    assert status["worlds"]["Ashwake"]["removed"] is True
    assert status["worlds"]["Meadowfold"]["published"] == 2
    assert status["worlds"]["Meadowfold"]["pending"] == {"generation": 4, "waits_for": WAITS_FOR_EMPTY}


def test_a_world_added_while_another_holds_an_early_document_waits_for_vhd_apply_alone(install: Install) -> None:
    reports(install)
    install.write(TWO_WORLDS + "\n[world.Emberfjord]\nport = 2462\n", PASSWORD)
    kept = install.daemon.request_restore("Meadowfold", BACKUP)
    install.daemon.step()

    assert restore_handed(install) == {"id": kept.id, "backup": BACKUP}
    assert install.pending("Emberfjord") == {"generation": 3, "waits_for": WAITS_FOR_APPLY}
    assert install.pending("Meadowfold") == {"generation": 3, "waits_for": WAITS_FOR_EMPTY}
    assert child_id("Emberfjord") not in install.store.load().handed


def test_an_early_document_that_is_the_full_one_takes_no_new_number(install: Install) -> None:
    reports(install)
    install.write(TWO_WORLDS + '\n[backups]\npath = "/srv/backups"\nkeep = 48\n')
    install.daemon.step()
    kept = install.daemon.request_restore("Meadowfold", BACKUP)
    install.daemon.step()

    assert install.handed(MEADOWFOLD) == (3, None)
    assert restore_handed(install) == {"id": kept.id, "backup": BACKUP}
    state = install.store.load()
    assert state.generation is not None and state.generation.number == 3
    assert state.handed[MEADOWFOLD].child == state.generation.children[MEADOWFOLD]
    assert install.pending("Meadowfold") == {"generation": 3, "waits_for": WAITS_FOR_APPLY}
