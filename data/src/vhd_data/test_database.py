"""The database service and intake against a real PostgreSQL. They run where its binaries are,
the data-layer image's test stage (scripts/check-data-layer.sh), and are skipped elsewhere."""

import itertools
import json
import socket
import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql

from vhd_data import schema
from vhd_data.broker import Broker, Ledger
from vhd_data.database import Database, Paths
from vhd_data.documents import Reader
from vhd_data.intake import ForeignSession, Telemetry, Unavailable
from vhd_data.rules import Rules
from vhd_data.test_commands import EACH as COMMAND_SESSIONS
from vhd_data.test_commands import Recorded as RecordedCommands
from vhd_data.test_documents import CONTRACTS, PASSWORD, STATUS_URL, write
from vhd_data.test_rules import check_audit
from vhd_data.test_rules import replay as replay_commands
from vhd_data.test_sessions import EACH, Recorded

BIN = Paths().bin
pytestmark = pytest.mark.skipif(not (BIN / "initdb").exists(), reason="no PostgreSQL here")

SESSION = "3f2a9c1e-7b4d-4e8a-9c2f-1a6b5d0e8f47"
OTHER = "0b7e4a2c-5d1f-4c3e-8a9b-2f6d1e0c7a35"
EMBER_OLD = "5c1d8e2a-4b7f-4a93-8d6e-0f3a2b9c7e14"
EMBER = "9e4b7a1c-2d5f-4f08-b3a6-6c8d1e0f2a59"
HOLLOW = "d2a6f0b8-3c9e-4e17-a5b4-7f1c8d3e6a20"
STILL = "7a3e1c9d-6b2f-4d58-9e0a-4c5b8f2d1e73"
AT = "2026-11-03T18:04:58Z"
WEB_MAP_PASSWORD = "Zk3Qp8Vr1Lx6Tn2Wc9Hb4Yd7Fj0GmSaX"
NEW_INTAKE_PASSWORD = "N3wPassw0rdN3wPassw0rdN3wPassw0r"
NEW_WEB_MAP_PASSWORD = "Mw5Ds2Kc8Rn1Bx7Tq4Lv9Hj3Fy6GpZaE"
BROKER_PASSWORD = "Bq4Xn7Ws2Kd9Lm5Rt8Vy1Hc6Fj3GpZaE"
SETTINGS_ON: dict[str, Any] = {
    "enabled": True,
    "world_per_minute": 60,
    "player_per_minute": 10,
    "expire_after_s": 60,
    "verbs": {"teleport": True},
}


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@dataclass
class Running:
    database: Database
    directory: Path
    port: int
    reports: list[dict[str, Any]]

    def intake(self, password: str = PASSWORD) -> Telemetry:
        return Telemetry(
            lambda: psycopg.connect(
                host="127.0.0.1", port=self.port, dbname="vhd", user="intake", password=password, connect_timeout=5
            )
        )

    def web_map(self, password: str = WEB_MAP_PASSWORD) -> psycopg.Connection[Any]:
        return psycopg.connect(
            host="127.0.0.1",
            port=self.port,
            dbname="vhd",
            user="web_map",
            password=password,
            connect_timeout=5,
            autocommit=True,
        )

    def owner(self) -> psycopg.Connection[Any]:
        return self.database.connect()

    def wait_for(self, state: str) -> None:
        for _ in range(100):
            if self.database.state.get()[0] == state:
                return
            threading.Event().wait(0.1)
        raise AssertionError(f"the database is {self.database.state.get()}, not {state}")


def database_documents(directory: Path, number: int, intake: str = PASSWORD, web_map: str = WEB_MAP_PASSWORD) -> None:
    generation = {"status_url": STATUS_URL, "status_interval_s": 1}
    passwords = {"intake": intake, "web_map": web_map, "broker": BROKER_PASSWORD}
    write(directory, generation, {"passwords": passwords}, number, secrets_contract=3)


@pytest.fixture(scope="module")
def running(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Running]:
    root = tmp_path_factory.mktemp("database")
    directory = root / "generation"
    database_documents(directory, 1)
    paths = Paths(generation=directory, cluster=root / "data" / "cluster", socket=root / "socket", contracts=CONTRACTS)
    (root / "data").mkdir()
    reports: list[dict[str, Any]] = []
    port = _free_port()
    service = Database(paths=paths, reader=Reader("database", directory, CONTRACTS), listen="127.0.0.1", port=port)
    service.reporter._post = lambda url, body, timeout: reports.append(json.loads(body))
    thread = threading.Thread(target=service.run, daemon=True)
    thread.start()
    up = Running(service, directory, port, reports)
    up.wait_for("running")
    yield up
    service.request_stop()
    thread.join(60)
    assert not thread.is_alive()


def position(player: str = "Steam_1", x: float = 1.0, at: str = AT) -> dict[str, Any]:
    return {"kind": "player.position", "at": at, "player": {"id": player}, "x": x, "y": 2.0, "z": 3.0}


def moment(second: int) -> str:
    return f"2026-11-03T18:05:{second:02d}Z"


def join(player: str, name: str, second: int) -> dict[str, Any]:
    return {"kind": "player.join", "at": moment(second), "player": {"id": player, "name": name}}


def leave(player: str, second: int) -> dict[str, Any]:
    return {"kind": "player.leave", "at": moment(second), "player": {"id": player}}


def test_the_database_reports_running_once_its_schema_is_applied(running: Running) -> None:
    assert running.reports
    assert running.reports[-1] == {"contract": 1, "generation": 1, "service": "database", "state": "running"}
    with running.owner() as connection:
        row = connection.execute("SELECT max(version) FROM schema_migration").fetchone()
    assert row is not None and row[0] == len(schema.migrations())


def test_intake_takes_a_batch_into_the_database(running: Running) -> None:
    telemetry = running.intake()
    telemetry.take(
        "Meadowfold",
        SESSION,
        [
            {"kind": "session.start", "at": AT},
            {"kind": "player.join", "at": AT, "player": {"id": "Steam_1", "name": "Sigrún"}},
            position(),
            {"kind": "player.leave", "at": AT, "player": {"id": "Steam_1"}},
        ],
    )
    with running.owner() as connection:
        session = connection.execute(
            "SELECT w.name, s.started_at IS NOT NULL FROM session s JOIN world w ON w.id = s.world_id WHERE s.id = %s",
            (SESSION,),
        ).fetchone()
        player = connection.execute("SELECT name FROM player WHERE id = 'Steam_1'").fetchone()
        joined = connection.execute("SELECT joined FROM presence WHERE session_id = %s ORDER BY joined", (SESSION,))
        positions = connection.execute("SELECT x, y, z FROM position WHERE session_id = %s", (SESSION,)).fetchall()
        assert session == ("Meadowfold", True)
        assert player == ("Sigrún",)
        assert [row[0] for row in joined] == [False, True]
        assert positions == [(1.0, 2.0, 3.0)]


def test_a_session_stays_with_the_world_that_first_sent_it(running: Running) -> None:
    telemetry = running.intake()
    telemetry.take("Meadowfold", OTHER, [position()])
    with pytest.raises(ForeignSession):
        telemetry.take("Ashwake", OTHER, [position(x=9.0)])
    with running.owner() as connection:
        rows = connection.execute("SELECT x FROM position WHERE session_id = %s", (OTHER,)).fetchall()
    assert rows == [(1.0,)]


def test_intake_may_write_telemetry_and_nothing_more(running: Running) -> None:
    with psycopg.connect(
        host="127.0.0.1", port=running.port, dbname="vhd", user="intake", password=PASSWORD, connect_timeout=5
    ) as connection:
        for statement in (
            "DELETE FROM position",
            "UPDATE world SET name = 'Elsewhere'",
            "CREATE TABLE intruder (id int)",
            "DROP TABLE presence",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), connection.transaction():
                connection.execute(statement)


def broker_connection(running: Running) -> psycopg.Connection[Any]:
    return psycopg.connect(
        host="127.0.0.1",
        port=running.port,
        dbname="vhd",
        user="broker",
        password=BROKER_PASSWORD,
        connect_timeout=5,
        autocommit=True,
    )


def test_the_broker_keeps_its_table_reads_who_is_present_and_touches_nothing_else(running: Running) -> None:
    with broker_connection(running) as connection:
        assert connection.execute("SELECT count(*) FROM command").fetchone() is not None
        assert connection.execute("SELECT count(*) FROM present_player").fetchone() is not None
        for statement in (
            "SELECT * FROM position",
            "SELECT * FROM live_player",
            "DELETE FROM command",
            "CREATE TABLE intruder (id int)",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), connection.transaction():
                connection.execute(statement)


def present(running: Running, world: str, players: list[str]) -> None:
    """Make players present in world, as intake would from a join and a position each."""
    with running.owner() as connection, connection.transaction():
        world_id = connection.execute(
            "INSERT INTO world (name) VALUES (%s) ON CONFLICT (name) DO UPDATE SET name = excluded.name RETURNING id",
            (world,),
        ).fetchone()[0]  # type: ignore[index]
        session = str(uuid.uuid4())
        connection.execute("INSERT INTO session (id, world_id) VALUES (%s, %s)", (session, world_id))
        for player in players:
            connection.execute(
                "INSERT INTO player (id, seen_at) VALUES (%s, now()) ON CONFLICT (id) DO NOTHING", (player,)
            )
            connection.execute(
                "INSERT INTO presence (session_id, player_id, joined, at) VALUES (%s, %s, true, now())",
                (session, player),
            )
            connection.execute(
                "INSERT INTO position (session_id, player_id, at, x, y, z) VALUES (%s, %s, now(), 0, 0, 0)",
                (session, player),
            )


def telemetry_row(
    running: Running, world: str, player: str, *, joined: bool = True, seen_s_ago: int = 0, session: str | None = None
) -> str:
    """player's presence and position in world's session, a new one unless named, the position
    received seen_s_ago seconds ago by the database's clock. Returns the session's id."""
    with running.owner() as connection, connection.transaction():
        if session is None:
            world_id = connection.execute(
                "INSERT INTO world (name) VALUES (%s) "
                "ON CONFLICT (name) DO UPDATE SET name = excluded.name RETURNING id",
                (world,),
            ).fetchone()[0]  # type: ignore[index]
            session = str(uuid.uuid4())
            connection.execute("INSERT INTO session (id, world_id) VALUES (%s, %s)", (session, world_id))
        connection.execute("INSERT INTO player (id, seen_at) VALUES (%s, now()) ON CONFLICT (id) DO NOTHING", (player,))
        connection.execute(
            "INSERT INTO position (session_id, player_id, at, x, y, z, received_at) "
            "VALUES (%s, %s, now() - make_interval(secs => %s), 0, 0, 0, now() - make_interval(secs => %s))",
            (session, player, seen_s_ago, seen_s_ago),
        )
        connection.execute(
            "INSERT INTO presence (session_id, player_id, joined, at) VALUES (%s, %s, %s, now())",
            (session, player, joined),
        )
        return session


def is_present(running: Running, world: str, player: str) -> bool:
    with broker_connection(running) as connection:
        found = connection.execute(
            "SELECT 1 FROM present_player WHERE world = %s AND player = %s", (world, player)
        ).fetchone()
        return found is not None


def test_present_players_follow_the_live_rule_with_their_ids(running: Running) -> None:
    here, left, gone = "Steam_76561190000000811", "Steam_76561190000000812", "Steam_76561190000000813"
    session = telemetry_row(running, "Presence", here)
    telemetry_row(running, "Presence", left, joined=False, session=session)
    assert is_present(running, "Presence", here)
    # A leave newer than the player's latest position: not present.
    assert not is_present(running, "Presence", left)
    # Present in one world is not present in another.
    assert not is_present(running, "Elsewhere", here)
    # An older session: the newest session has the player no more.
    telemetry_row(running, "Older", gone)
    telemetry_row(running, "Older", here)
    assert not is_present(running, "Older", gone)
    assert is_present(running, "Older", here)


def test_a_player_is_present_while_seen_within_three_position_intervals(running: Running) -> None:
    recent, stale = "Steam_76561190000000821", "Steam_76561190000000822"
    session = telemetry_row(running, "Window", recent, seen_s_ago=80)
    telemetry_row(running, "Window", stale, seen_s_ago=100, session=session)
    assert is_present(running, "Window", recent)
    assert not is_present(running, "Window", stale)


def test_the_brokers_window_is_the_web_maps() -> None:
    view = (Path(schema.__file__).parent / "migrations" / "003_command.sql").read_text()
    web_map = Path(__file__).resolve().parents[3] / "web-map" / "src" / "server" / "players.ts"
    assert "now() - interval '90 seconds'" in view
    if web_map.exists():
        assert "export const LIVE_WINDOW_S = 90;" in web_map.read_text()


def test_a_command_is_due_until_its_expiry_and_expires_at_it(running: Running) -> None:
    world, player = "Boundary", "Steam_76561190000000831"
    present(running, world, [player])
    ledger = Ledger(lambda: broker_connection(running))
    rules = Rules(ledger, CONTRACTS)
    at = datetime.now(UTC).replace(microsecond=0)
    body = {"contract": 1, "issuer": {"kind": "player", "player": player}, "verb": "banner", "args": {"text": "Hi."}}
    key = rules.issue(world, json.dumps(body).encode(), SETTINGS_ON, at)["command"]["key"]

    expiry = at + timedelta(seconds=SETTINGS_ON["expire_after_s"])
    assert ledger.due(world, expiry - timedelta(seconds=1), 10)
    assert ledger.due(world, expiry, 10) == []
    assert ledger.expire(expiry) == 1
    row = ledger.find(key)
    assert row is not None and (row.state, row.reason) == ("expired", "expired")


def test_a_handed_command_is_never_expired_and_its_late_outcome_is_recorded(running: Running) -> None:
    world, player = "Late", "Steam_76561190000000841"
    present(running, world, [player])
    ledger = Ledger(lambda: broker_connection(running))
    rules = Rules(ledger, CONTRACTS)
    at = datetime.now(UTC).replace(microsecond=0)
    body = {"contract": 1, "issuer": {"kind": "player", "player": player}, "verb": "banner", "args": {"text": "Hi."}}
    key = rules.issue(world, json.dumps(body).encode(), SETTINGS_ON, at)["command"]["key"]
    rules.poll(world, at)
    later = at + timedelta(minutes=5)

    rules.sweep(later)
    assert rules.poll(world, later)["commands"] == []
    report = json.dumps({"contract": 1, "key": key, "outcome": "ran"}).encode()
    assert rules.outcome(world, report, later) == (204, None)
    row = ledger.find(key)
    assert row is not None and row.state == "ran"


def test_the_broker_signs_in_again_after_the_database_drops_it(running: Running) -> None:
    ledger = Ledger(lambda: broker_connection(running))
    assert ledger.requests_since("Steam_76561190000000851", datetime.now(UTC)) == 0
    with running.owner() as connection:
        connection.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE usename = 'broker' AND pid <> pg_backend_pid()"
        )
        connection.commit()

    # A read tries once more on a new connection.
    assert ledger.requests_since("Steam_76561190000000851", datetime.now(UTC)) == 0


@COMMAND_SESSIONS
def test_each_recorded_command_session_replays_through_the_command_table(
    running: Running, recorded: RecordedCommands
) -> None:
    world = f"Replay {recorded.name}"
    present(running, world, recorded.players)

    check_audit(recorded, *replay_commands(recorded, Ledger(lambda: broker_connection(running)), world))


def test_a_broker_restart_loses_no_command(running: Running) -> None:
    world, player = "Restarted", "Steam_76561190000000801"
    present(running, world, [player])
    settings = {
        "enabled": True,
        "world_per_minute": 60,
        "player_per_minute": 10,
        "expire_after_s": 60,
        "verbs": {"teleport": True},
    }
    body = {
        "contract": 1,
        "issuer": {"kind": "player", "player": player},
        "verb": "teleport",
        "player": player,
        "args": {"x": 1, "z": 2},
    }
    issued_at = datetime.now(UTC).replace(microsecond=0)
    before = Rules(Ledger(lambda: broker_connection(running)), CONTRACTS)
    created = before.issue(world, json.dumps(body).encode(), settings, issued_at)["command"]

    after = Rules(Ledger(lambda: broker_connection(running)), CONTRACTS)
    assert after.poll(world, issued_at) == {"contract": 1, "commands": [created]}


def test_the_broker_signs_in_with_the_password_its_secrets_carry(running: Running, tmp_path: Path) -> None:
    commands = {"enabled": False, "world_per_minute": 60, "player_per_minute": 10, "expire_after_s": 60}
    generation = {
        "status_url": STATUS_URL,
        "status_interval_s": 1,
        "database": {"host": "127.0.0.1", "port": running.port, "name": "vhd", "user": "broker"},
        "worlds": {},
        "commands": {**commands, "verbs": {"teleport": False}},
    }
    write(tmp_path, generation, {"password": BROKER_PASSWORD})
    held = Broker(reader=Reader("broker", tmp_path, CONTRACTS), contracts=CONTRACTS)
    held.reporter._post = lambda url, body, timeout: None

    held.step(float("-inf"))

    assert held.state.get() == ("running", None)


@pytest.fixture(scope="module")
def played(running: Running) -> None:
    """Emberfall's older session holds Eir and a stale spot of Alva's; its newer one holds Alva, Bryn,
    Cade, Dag and Gro. Hollowmere holds Fenn. A world's newest session is the one intake took last."""
    telemetry = running.intake()
    telemetry.take(
        "Emberfall",
        EMBER_OLD,
        [join("Steam_25", "Eir", 1), position("Steam_25", 5.0, moment(2)), position("Steam_21", 4.0, moment(3))],
    )
    telemetry.take("Hollowmere", HOLLOW, [join("Steam_26", "Fenn", 1), position("Steam_26", 60.0, moment(2))])
    telemetry.take(
        "Emberfall",
        EMBER,
        [
            # Alva joined and moved.
            join("Steam_21", "Alva", 10),
            position("Steam_21", 11.0, moment(11)),
            # Bryn left after moving.
            join("Steam_22", "Bryn", 10),
            position("Steam_22", 12.0, moment(11)),
            leave("Steam_22", 12),
            # Cade left, rejoined and moved.
            join("Steam_23", "Cade", 10),
            position("Steam_23", 13.0, moment(11)),
            leave("Steam_23", 12),
            join("Steam_23", "Cade", 13),
            position("Steam_23", 14.0, moment(14)),
            # Dag sent positions and never a join.
            position("Steam_24", 15.0, moment(11)),
            # Gro's leave is older than the position that came after it.
            join("Steam_27", "Gro", 10),
            leave("Steam_27", 11),
            position("Steam_27", 16.0, moment(12)),
        ],
    )
    telemetry.reset()


def live(running: Running, world: str) -> dict[str | None, float]:
    """The world's live players by name, each with the x of where they were last seen."""
    with running.owner() as connection:
        rows = connection.execute("SELECT name, x FROM live_player WHERE world = %s", (world,)).fetchall()
    return {row[0]: row[1] for row in rows}


def test_a_player_who_joined_and_moved_is_live_where_the_newest_session_saw_them(
    running: Running, played: None
) -> None:
    assert live(running, "Emberfall")["Alva"] == 11.0


def test_a_player_who_left_after_their_last_position_is_not_live(running: Running, played: None) -> None:
    assert "Bryn" not in live(running, "Emberfall")


def test_a_player_who_left_and_rejoined_and_moved_is_live_where_they_moved(running: Running, played: None) -> None:
    assert live(running, "Emberfall")["Cade"] == 14.0


def test_a_leave_older_than_the_latest_position_leaves_a_player_live(running: Running, played: None) -> None:
    assert live(running, "Emberfall")["Gro"] == 16.0


def test_a_player_with_positions_and_no_join_is_live_with_no_name(running: Running, played: None) -> None:
    assert live(running, "Emberfall")[None] == 15.0


def test_a_player_in_an_older_session_is_not_live(running: Running, played: None) -> None:
    assert "Eir" not in live(running, "Emberfall")


def test_each_world_shows_its_own_players(running: Running, played: None) -> None:
    assert live(running, "Emberfall") == {"Alva": 11.0, "Cade": 14.0, "Gro": 16.0, None: 15.0}
    assert live(running, "Hollowmere") == {"Fenn": 60.0}


def test_a_live_player_carries_the_times_of_their_latest_position(running: Running, played: None) -> None:
    with running.owner() as connection:
        seen = connection.execute("SELECT at, received_at FROM live_player WHERE name = 'Cade'").fetchone()
        taken = connection.execute("SELECT at, received_at FROM position WHERE player_id = 'Steam_23' AND x = 14.0")
        assert seen is not None and seen == taken.fetchone()


def test_the_live_players_have_no_id_column(running: Running) -> None:
    with running.owner() as connection:
        columns = connection.execute("SELECT * FROM live_player LIMIT 0").description
    assert columns is not None
    assert [column.name for column in columns] == ["world", "name", "x", "y", "z", "at", "received_at"]


def test_the_live_players_are_a_security_barrier(running: Running) -> None:
    with running.owner() as connection:
        row = connection.execute("SELECT reloptions FROM pg_class WHERE relname = 'live_player'").fetchone()
    assert row is not None
    assert row[0] == ["security_barrier=true"]


@pytest.fixture(scope="module")
def web_map(running: Running) -> Iterator[psycopg.Connection[Any]]:
    """A connection signed in as the web map's role, with the password the first generation handed the
    database. The running database has applied it before it reports running."""
    with running.web_map() as connection:
        yield connection


def test_the_web_map_reads_the_live_players(web_map: psycopg.Connection[Any], played: None) -> None:
    rows = web_map.execute("SELECT name, x FROM live_player WHERE world = 'Hollowmere'").fetchall()
    assert rows == [("Fenn", 60.0)]


# The statements the web map sends (web-map/src/server/players.ts), whose test pins the same text.
# psycopg sends the 90 as text of no stated type, as node-postgres does.
WEB_MAP_CHECK = "SELECT 1 FROM live_player LIMIT 0"
WEB_MAP_READ = (
    "SELECT world, name, x, y, z FROM live_player "
    "WHERE received_at > now() - make_interval(secs => %s) "
    "ORDER BY world, name NULLS LAST"
)


def test_the_web_maps_read_drops_a_player_not_seen_for_three_position_intervals(
    running: Running, web_map: psycopg.Connection[Any], played: None
) -> None:
    telemetry = running.intake()
    telemetry.take(
        "Stillwater",
        STILL,
        [
            join("Steam_31", "Hild", 1),
            position("Steam_31", 31.0, moment(2)),
            join("Steam_32", "Ivar", 1),
            position("Steam_32", 32.0, moment(2)),
        ],
    )
    telemetry.reset()
    with running.owner() as owner:
        owner.execute("UPDATE position SET received_at = now() - interval '89 seconds' WHERE player_id = 'Steam_31'")
        owner.execute("UPDATE position SET received_at = now() - interval '91 seconds' WHERE player_id = 'Steam_32'")
    rows = web_map.execute(WEB_MAP_READ, ("90",)).fetchall()
    assert [row for row in rows if row[0] == "Stillwater"] == [("Stillwater", "Hild", 31.0, 2.0, 3.0)]
    # The web map groups the rows as they come, so a world's rows come together.
    worlds = [world for world, _ in itertools.groupby(row[0] for row in rows)]
    assert len(worlds) == len(set(worlds)) > 1


def replay(running: Running, recorded: Recorded) -> None:
    """Take a recorded session's batches through intake into its own world, then backdate what each
    batch put in position.received_at to the age the material gives it."""
    telemetry = running.intake()
    for age, batch in recorded.batches:
        with running.owner() as owner:
            row = owner.execute("SELECT clock_timestamp()").fetchone()
        assert row is not None
        telemetry.take(recorded.name, batch["session"], batch["events"])
        with running.owner() as owner:
            owner.execute(
                "UPDATE position SET received_at = now() - make_interval(secs => %s::float8) "
                "WHERE session_id = %s AND received_at >= %s",
                (age, batch["session"], row[0]),
            )
    telemetry.reset()


def by_name(players: list[tuple[str | None, float]]) -> list[tuple[str | None, float]]:
    return sorted(players, key=lambda player: (player[0] is None, player[0] or "", player[1]))


@EACH
def test_a_recorded_session_leaves_the_live_players_its_material_says(
    running: Running, web_map: psycopg.Connection[Any], recorded: Recorded
) -> None:
    replay(running, recorded)
    with running.owner() as owner:
        rows = owner.execute("SELECT name, x FROM live_player WHERE world = %s", (recorded.name,)).fetchall()
    assert by_name([(name, x) for name, x in rows]) == by_name(recorded.view)
    seen = web_map.execute(WEB_MAP_READ, ("90",)).fetchall()
    assert by_name([(name, x) for world, name, x, _, _ in seen if world == recorded.name]) == by_name(recorded.web_map)


def test_the_web_maps_check_reads_no_row_and_is_still_refused_without_the_grant(
    running: Running, web_map: psycopg.Connection[Any]
) -> None:
    assert web_map.execute(WEB_MAP_CHECK).fetchall() == []
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        web_map.execute("SELECT 1 FROM position LIMIT 0")


def test_the_web_map_is_refused_every_table(running: Running, web_map: psycopg.Connection[Any]) -> None:
    with running.owner() as owner:
        tables = [row[0] for row in owner.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")]
    assert {"world", "session", "player", "presence", "position", "schema_migration"} <= set(tables)
    for table in tables:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            web_map.execute(sql.SQL("SELECT 1 FROM {}").format(sql.Identifier(table)))


def test_the_web_map_may_write_nothing(web_map: psycopg.Connection[Any]) -> None:
    for statement in (
        "INSERT INTO world (name) VALUES ('Elsewhere')",
        "UPDATE player SET name = 'Elsewhere'",
        "DELETE FROM position",
        "CREATE TABLE intruder (id int)",
        "DROP VIEW live_player",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            web_map.execute(statement)


def test_a_database_that_ran_only_the_first_migration_takes_the_rest_at_its_next_start(running: Running) -> None:
    with running.database.connect("postgres", autocommit=True) as connection:
        connection.execute("CREATE DATABASE upgrade")
    try:
        with running.database.connect("upgrade") as connection:
            schema.apply(connection, "upgrade", {})
            connection.execute("DROP VIEW present_player")
            connection.execute("DROP TABLE command")
            connection.execute("DROP VIEW live_player")
            connection.execute("DELETE FROM schema_migration WHERE version > 1")
            connection.commit()
            assert schema.apply(connection, "upgrade", {}) == len(schema.migrations())
            assert connection.execute("SELECT count(*) FROM live_player").fetchone() == (0,)
            assert connection.execute("SELECT count(*) FROM command").fetchone() == (0,)
            assert connection.execute("SELECT count(*) FROM present_player").fetchone() == (0,)
    finally:
        with running.database.connect("postgres", autocommit=True) as connection:
            connection.execute("DROP DATABASE upgrade")


def test_a_wrong_password_cannot_sign_in(running: Running) -> None:
    with pytest.raises(Unavailable):
        running.intake("x" * 32).check()


def test_a_new_password_is_applied_in_place(running: Running) -> None:
    database_documents(running.directory, 2, NEW_INTAKE_PASSWORD)
    for _ in range(100):
        try:
            running.intake(NEW_INTAKE_PASSWORD).check()
            break
        except Unavailable:
            threading.Event().wait(0.1)
    else:
        raise AssertionError("intake cannot sign in with its new password")
    with pytest.raises(Unavailable):
        running.intake(PASSWORD).check()


def test_a_new_web_map_password_is_applied_in_place(running: Running) -> None:
    database_documents(running.directory, 3, NEW_INTAKE_PASSWORD, NEW_WEB_MAP_PASSWORD)
    try:
        for _ in range(100):
            try:
                with running.web_map(NEW_WEB_MAP_PASSWORD) as connection:
                    connection.execute(WEB_MAP_CHECK)
                break
            except psycopg.OperationalError:
                threading.Event().wait(0.1)
        else:
            raise AssertionError("the web map cannot sign in with its new password")
        with pytest.raises(psycopg.OperationalError):
            running.web_map(WEB_MAP_PASSWORD)
    finally:
        # The module's other tests sign in with the first generation's passwords.
        database_documents(running.directory, 4)
        for _ in range(100):
            try:
                with running.web_map():
                    running.intake().check()
                break
            except (psycopg.OperationalError, Unavailable):
                threading.Event().wait(0.1)
        else:
            raise AssertionError("the first generation's passwords were not applied again")


def test_applying_again_changes_nothing(running: Running) -> None:
    with running.owner() as connection:
        before = connection.execute("SELECT count(*) FROM schema_migration").fetchone()
        schema.apply(connection, "vhd", {"intake": NEW_INTAKE_PASSWORD})
        after = connection.execute("SELECT count(*) FROM schema_migration").fetchone()
    assert before == after


def test_a_database_newer_than_the_release_is_refused(running: Running) -> None:
    with running.owner() as connection:
        connection.execute("INSERT INTO schema_migration (version) VALUES (99)")
        connection.commit()
        try:
            with pytest.raises(ValueError, match="newer than this release"):
                schema.apply(connection, "vhd", {"intake": PASSWORD})
        finally:
            connection.rollback()
            connection.execute("DELETE FROM schema_migration WHERE version = 99")
            connection.commit()


def logged(caplog: pytest.LogCaptureFixture, text: str) -> bool:
    """Whether a line of PostgreSQL's output with text reaches the log within a few seconds."""
    for _ in range(100):
        if any(m.startswith("postgres: ") and text in m for m in caplog.messages):
            return True
        threading.Event().wait(0.05)
    return False


def probe(running: Running, user: str) -> None:
    """Sign in as a user no install has, so PostgreSQL logs a line that names it."""
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(
            host="127.0.0.1", port=running.port, dbname="vhd", user=user, password="x" * 32, connect_timeout=5
        )


def test_postgresqls_own_output_reaches_the_services_log(running: Running, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger="vhd_data.database")
    probe(running, "vhd_probe_output")

    assert logged(caplog, 'password authentication failed for user "vhd_probe_output"')


def test_a_failed_role_statement_logs_no_password(running: Running, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger="vhd_data.database")
    secret = "Qv7Rn2Lx9Tk4Wb6Hc1Yd8Fj3Gm5Sp0Za"
    # A name PostgreSQL reserves: its CREATE ROLE fails, and carries the password.
    with running.owner() as connection, pytest.raises(psycopg.Error, match="reserved"):
        schema.apply(connection, "vhd", {"pg_vhd_check": secret})
    # PostgreSQL logs an error, with its statement, before it answers the client, and the output is
    # one pipe in order: once a line written after the answer is logged, the statement would be too.
    probe(running, "vhd_probe_statement")

    assert logged(caplog, 'for user "vhd_probe_statement"')
    assert any("reserved" in message for message in caplog.messages)
    assert not any(secret in message for message in caplog.messages)
