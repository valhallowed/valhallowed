# Glossary

The one dictionary for Valhallowed. Every doc, diagram and agent instruction in
this repo uses these terms with exactly these meanings. A new term, or a new
meaning for an old one, lands here first.

## Terms

**Acceptance** — Installing images from the registry, anonymously, on a clean
runner, then checking that the install works. The same check runs on a local
build for a pull request and in `make accept`. It waits for the world to load,
then runs each acceptance check, a file of its own in `scripts/` named
`accept-NN-*.sh`, in name order.

**Acceptance material** — Recorded sessions, world saves, schema constraints
and chat-command contracts that every capability must keep. Synthesized or
anonymized; never real player data.

**Admin console** — The control plane's web interface for server managers:
status, manifest errors, changes, worlds, backups and logs. Listens on the
host's loopback unless the manifest opens it. Not the web map.

**Assistant** — The capability that answers players' questions in game, worded
by an LLM provider from facts the data layer computed (B7). Off without its
secret.

**Audit** — The broker's record of every command: each command's row, and each
refusal at issue as a row with no key, with its issuer, verb and reason.

**Backup** — A copy of a world's complete save in that world's own folder of
the install's backups: taken by its game runtime from the world's newest save
while the world runs, or by an import from a save the server manager put in the
install folder. A restore replaces a world's save from one.

**Backup record** — The `backup.json` beside a backup's files, naming its
world, its save and each file, held to its contract (`game-runtime.backup`).

**Board** — The `valhallowed` GitHub project, where delivery progress lives:
one issue per slice or other piece of planned work, each in a column from
Backlog to Done.

**Boundary** — A point inside VHD where data or control crosses between two
parts. Each boundary has one typed contract, one validator on the receiving
side and a stated failure behaviour. Not the ingress, which is where things
enter VHD from outside.

**Bring your own (BYO)** — Using your own service in place of a built-in
default, such as an external database. Set through the manifest and secrets;
it never changes a code path.

**Broker** — The data-layer service that creates, queues and audits commands.
Nothing else creates a command.

**Candidate** — A version on its way to release: a commit build's images
promoted to an `X.Y.Z-rc.N` tag. It runs on the candidate channel before a
release tag promotes it.

**Capability** — A unit of function that switches on independently: telemetry,
in-game commands, chat relay, assistant, web map, sign-in. It declares what it
depends on, and its failure degrades only itself.

**Change cost** — What applying a setting change requires: live, service
restart or game-server restart. Every setting and secret carries one in its
schema, beside what applies it: the control plane or `vhd apply`.

**Channel** — A release stream a consumer follows: commit builds, candidates
or releases.

**Chat relay** — The capability that mirrors world events to an outside chat
service, such as Discord, and accepts commands from it.

**Child** — A container in an install that the control plane configures and
reports on: a game runtime or a data-layer service. Compose runs it (G13).

**CLI** — `vhd`, the control plane's command-line client, run from the control
plane's image. `vhd apply` brings an install's containers in line with its
current generation, and `vhd import` and `vhd export` move a world's save in
and out of its backups. Each runs as a one-shot container that only the server
manager starts, with the Docker socket for that run only (G13).

**Command** — A request to change the game. Created only by the broker,
executed only by the plugin on the game thread, and audited.

**Consumer** — Anyone running a VHD release, the maintainers included. Every
consumer gets the same artifacts and the same settings.

**Control API** — The control plane's single typed interface. The TUI, the
admin console and the CLI are its clients.

**Control plane** — The part of VHD that owns ingress, reconcile, child
lifecycle, operator actions and status. Needed to start or change an install,
not to keep it running. It holds no Docker socket (G13).

**Data layer** — Telemetry intake, persistence, the broker, the chat relay, the
web map and the database. Each service runs as its own child (G14).

**Default** — What VHD uses when the manifest says nothing: a value or a
built-in service. Every default works with no setup.

**Early document** — What a world is handed for its restore while another
change to it waits for an empty world or for `vhd apply`: the last document it
was handed, with the newest backup settings, updates and restore. It goes under
the generation's number, which labels it for that world alone. The generation
then takes the next number with every document the same, which the other
children adopt in place, and the world's full document follows under it.

**Effective configuration** — The complete configuration reconcile derives from
the manifest, secrets and defaults. Children read only this.

**Export** — An operator action that copies one of a world's backups, the
newest by default, into a folder of its own in the install folder, in the
layout the game reads, owned by the install folder's owner. `vhd export` runs
the game runtime's image to copy it, sandboxed.

**Exposure profile** — The set of ports and addresses an install opens beyond
the host: LAN, public direct, public with TLS, or game only. Every port in a
profile is a default the manifest can change.

**Game build** — The Steam build id of the Valheim dedicated server: what the
plugin is built against, and what a game runtime installs. Steam's public game
build is the one it offers every server, which each start installs.

**Game runtime** — A child that runs one world: the Valheim dedicated server,
BepInEx and the plugin, under its supervisor. It runs what the control plane
hands it and sets no policy.

**Generation** — One numbered effective configuration of the whole install.
Reconcile produces it whole or not at all: when a new manifest is rejected,
the last good generation keeps running. Each child receives its own part, its
generation document (B1), and adopts all of it or none.
A world whose change waits may first be handed an early document (see Early
document).

**Hold** — A game runtime whose game is not running, without a Docker socket
(G13): after the world failed world truth; while its files are replaced at a
start, before the game launches; or, for a world with no save whose restore did
not end done, or whose newest restore's record cannot be read, until another
restore is asked for, so no empty world is made in its place.

**Host check** — The control plane's comparison of what the manifest asks for
with what the host has: the worlds' resource limits added up against the host's
memory and CPUs, and each world's free disk against the reserve its runtime
keeps there, both as its runtime reports them. A shortfall is a warning in status, never
a silent failure, and never stops a world. A port already taken shows at
`vhd apply`, which is what publishes ports.

**Idempotency key** — The key the broker gives each command. The plugin keeps
each key, across restarts of its world, until its command expires, and runs
no key twice: a command handed over again is not run again, and gets the
outcome the plugin reported first.

**Import** — An operator action that takes a 1.0+ save the server manager put
in the install folder, validates it, keeps it as a backup of its world and
restores it. `vhd import` runs the game runtime's image to validate and keep
it, sandboxed, and writes the same restore record the control API's restore
writes, without waiting for the world's runtime to report the backup.

**Ingress** — Where settings, secrets and operator actions enter VHD from
outside. There is exactly one, and the control plane owns it.

**Install** — One running copy of VHD: a control plane and its children, run
by Compose as one project.

**Intake** — The data-layer service that receives telemetry from the plugin
(B2) and persists it.

**Issuer** — Whatever asks the broker for a command: the plugin for a
player's chat command, the web map's chat, the chat relay or an operator
action. An issuer asks; only the broker creates the command.

**Lane** — One of three isolated ways VHD runs on a host. Build makes
artifacts, dev is a full install with a throwaway world, and consumer runs
released artifacts only.

**Live player** — A player in their world's newest session who has not left
since and was seen within three position intervals. docs/architecture.md
§ Data layer says why.

**Log** — A child's own lines, one event each, kept by Docker and in a bounded
file: in the child's folder of the install's `logs` volume, or for the control
plane in its own volume. The control plane reads them and serves them through
the control API. A game runtime's log is its supervisor's, with the game
server's output; the database's carries PostgreSQL's.

**Manifest** — The one TOML file a server manager writes to configure an
install. Checked against the manifest schema; never holds secrets.

**Manifest schema** — The versioned JSON Schema for the manifest,
`schema/manifest.schema.json`: every setting with its type, default, change cost
and what applies it. With the secrets schema, it produces validation, defaults,
each child's configuration and the settings reference.

**Map export** — What the plugin writes with a world's map, into the map
export directory in the world's data volume that its config names (B12): a
raster of the world as the game's world generator samples it, and the meta that
says which world, seed, generator version, water level, resolution and extent it
covers. The input to world render (B5).

**Merge queue** — GitHub's queue in front of `main`. It takes one ready pull
request at a time and merges it once the merge gate passes again on it merged
with the newest `main`, so no branch is rebased only to catch up, and every
merge is a commit build.

**Meta** — The map export's `meta.json`: the world's name, seed, generator
version, water level and the raster's geometry, with the raster's length and
SHA-256. The plugin writes it last, so a meta always follows the raster it
names.

**Milestone** — A set of slices that together reach a point in the delivery
order, tracked as a GitHub milestone. It lands in one or more pull requests.

**Nightly game check** — The pipeline job, every night, that checks the
newest commit against the newest game build. A candidate needs a recent pass
of it.

**Operator action** — A one-off request to the control plane, such as
restoring a backup, importing or exporting a world, or reading logs: through
the control API, or, for an import or an export, through its CLI, `vhd`.
Validated by the control plane, like the manifest.

**Outcome** — What a world's plugin reports for a command it was handed: `ran`
or `refused`, with why. The broker audits it.

**Pending change** — A validated change waiting until it can apply: a
game-server restart, a restore or an import while players are online, or a
change to the containers, such as a port or a resource limit, that waits for
`vhd apply`. A restore, an import's among them, is the one handed at once to
its world's runtime, which holds it until the world is empty (docs/architecture.md,
"Restart gating is shared"); the rest wait in the control plane.

**Player** — A person playing in a world. Players use the game and the web map;
they never touch the control plane.

**Plugin** — The VHD BepInEx plugin loaded into each game runtime. It captures
telemetry and executes commands.

**Position interval** — The longest a connected player's position goes unsent:
30 seconds, moved or not, fixed in the plugin. A live player was seen within
three of them.

**Promotion** — Applying a version tag to images already in the registry.
Candidates and releases are promoted, never rebuilt (G12).

**Raster** — The map export's `raster.bin`: a square, top-down grid of the world
in world space, each pixel holding its biome, height and forest factor, as the
world generator samples them.

**Reconcile** — The control-plane step that merges the manifest, secrets and
defaults into a new generation.

**Record** — Player-authored data such as a map marker or a journal entry.
Stored by the data layer; never becomes a command. A backup's record and a
restore's record are files of their own, with entries of their own.

**Registry** — The public image store VHD publishes to: GHCR (G10). The line
between building VHD and running it.

**Release** — A versioned set of VHD artifacts that share one version: the
images, `compose.yaml`, the plugin artifact and the manifest and secrets
schemas.

**Resource limits** — The memory and CPU a world's game runtime may use, set
on its container: `world.<save name>.memory` and `world.<save name>.cpus`. Each
is a default the manifest can change (G9), costs a game-server restart, and
waits as a pending change until `vhd apply` (G13), as a port change does. The
host check compares them with what the host has.

**Restore** — An operator action that replaces a world's save with one of its
backups, through a hold, once the save it replaces is backed up. That save is
kept aside until world truth passes the restored one, even when it cannot be
backed up; a restored save that loads empty is swapped back.

**Restore record** — The `restore.json` and `restore-done.json` in a world's
data volume, saying what a restore is doing and how it ended.

**Retro** — The review a pull request passes before it is marked ready, and
the fixes it calls for. AGENTS.md § Delivering says what it covers.

**Second reader** — A reviewer who wrote none of a pull request and reads its
whole diff in its retro. AGENTS.md § Delivering says which pull requests need
one.

**Secrets** — Sensitive values. A server manager supplies those that cannot
be generated, such as a world's password or a chat service token, in a TOML
file apart from the manifest, under the keys the secrets schema lists. VHD
generates the rest, such as each service's database password.

**Secrets schema** — The versioned JSON Schema for the secrets file,
`schema/secrets.schema.json`: the closed list of secret keys, each with its
format, change cost and what applies it.

**Server manager** — The person who operates an install through the control
plane. Not a player.

**Service** — One part of the data layer, run as its own child (G14): intake,
the database, the web map, the broker and the chat relay. A system
outside VHD, such as a chat service or your own database, is an outside service.

**Session** — One load of a world. The plugin names it at each load, and
telemetry carries its id, so players left over from an earlier run are fenced
off.

**Settings reference** — The user-facing list of every setting with its
default, change cost, what applies it and its effect. The manifest and
secrets schemas are its source, so it cannot disagree with them.

**Sign-in** — The capability that signs a player in to the web map through
Steam (B9). Only people the game has seen can sign in.

**Slice** — One deliverable of a milestone that keeps `main` green on its own,
tracked as one issue on the board once its milestone is current or next. It
belongs to one track and has a size: S, M or L.

**Status** — The control plane's report on an install and its children. It
reports world truth, not container health.

**Supervisor** — The game runtime's own process. It reads the generation,
downloads SteamCMD and the dedicated server, starts the server with BepInEx
and the plugin, stops it with a save, backs its world up, updates the server
under the update policy, holds, and reports status. It restarts the game for a
new generation only once it counts no players, unless the server manager
confirmed the restart, and for another public game build under the default
update policy only once it counts no players.

**Telemetry** — What the plugin observes in a world and sends to intake (B2):
chat, presence, positions and world events. Observations, so a failure drops
them and the game never waits.

**Track** — One of three lines of delivery that run side by side: pipeline,
control plane and capability. Each owns its directories, so slices in
different tracks can be open at the same time. AGENTS.md § Delivering says
what each owns.

**TUI** — The control plane's terminal interface. Same control API as the admin
console; for hosts where a browser is unavailable or unwanted.

**Update policy** — When a world's game runtime updates the dedicated server:
by default once its world is empty after Steam's public game build differs
from its own, or only when it next starts (`at-start`).

**Valhallowed (VHD)** — The published product: a self-hosted Valheim server
with the plugin, telemetry, commands and the web map, configured through one
manifest. VHD is the short form. Home: valhallowed.com.

**Verb** — What a command does, such as a banner, a whisper or a teleport.
Each verb is allow-listed and has a tier by consequence: cosmetic,
owner-routed, unguarded or creation. Cosmetic verbs run once in-game commands
are switched on; each verb of a higher tier has a switch of its own.

**Walking skeleton** — The first end-to-end release: built, published,
installed from the registry on a clean host, with one live player on the web
map.

**Web map** — The player-facing web app: world map, journal and chat. Not the
admin console.

**World** — One Valheim save and the game runtime that serves it.

**World ports** — The UDP ports a world reserves on the host: its port through
port+2.

**World render** — Turning a world's map export into the web map's base image,
which the page draws under its live players by world coordinates. Runs on the
install, so no image carries a world's map.

**World truth** — Whether a world actually loaded, checked against its save.
The opposite of trusting container health.

## Words we don't use

Common words that VHD docs avoid, and what to say instead. CI rejects the first
three in docs and agent instructions.

| Avoid | Say |
|---|---|
| sidecar | data layer |
| basemap | world render output |
| write path | commands (broker plus plugin execution) |
| stack, for a running copy of VHD | install, or world when it means one game server |
| fleet | consumers, or the worlds of one install |
| operator, for the person | server manager ("operator action" keeps its name) |
