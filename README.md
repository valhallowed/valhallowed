# Valhallowed

A self-hosted Valheim dedicated server with a server-side plugin, telemetry,
governed in-game commands and a web map, configured through one manifest. VHD
for short. Its home is [valhallowed.com](https://valhallowed.com).

The [board](https://github.com/orgs/valhallowed/projects/1) shows what is
built.

## Docs

| Doc | What it covers |
|---|---|
| [Architecture](docs/architecture.md) | What VHD is, the rules it is built under, and the decisions still open |
| [Glossary](docs/glossary.md) | Every term, with exactly one meaning |
| [Schema](schema/) | Every setting and secret key, with its default and change cost |
| [Brand](docs/brand.md) | The name, the two voices, what the colours mean |
| [Design](design/README.md) | The design system: tokens and fonts |
| [Diagrams](docs/diagrams/README.md) | Interactive pages that draw the architecture |

## Releases

Images live at `ghcr.io/valhallowed/<component>`. How they are built and
promoted, and what a release attaches, is in [Architecture §
Releases](docs/architecture.md#releases).

## Installing

Needs Docker Engine 26 or newer with Compose, on an x86-64 host. In a folder
of its own, on a path that holds no `:`, which Docker cannot mount and `vhd`
refuses:

1. Download a release's `compose.yaml`.
2. Write `manifest.toml`. One world on every default takes two lines; see
   [`schema/examples/valid`](schema/examples/valid/).
3. For a world password, write `secrets.toml` beside it, readable by you
   alone.
4. Run `docker compose run --rm vhd apply`, and
   `docker compose run --rm vhd status` to see each world and the data
   layer's services.

`vhd apply` adds `COMPOSE_IGNORE_ORPHANS=true` to the folder's `.env`: the
host's Compose would otherwise call the install's own containers orphans of
`compose.yaml` and suggest `--remove-orphans`, which would delete them.

Edit either file and the control plane applies the change, keeping a game-server
restart pending while players are online. A change to the containers themselves,
such as a new world, port or backups folder, waits for the next `vhd apply`.

Each world updates the game when it starts, and while it runs checks Steam for
another game build every 15 minutes, or as `updates.every` says. By default it
restarts to update once no players are online, saving and backing up its world
first; with `updates.policy = "at-start"` it waits for its next start.
`vhd status` names each world's game build, and one that waits.

## Backups and restore

Each world's runtime backs its save up into the install's backups folder, in a
folder of its own: after the game saves, at most hourly; after every clean stop;
at a start, of a save no backup holds yet; and before an action replaces the
save. A new world has nothing to back up until the game first saves it.
`vhd backups <save name>` lists a world's backups, newest first.
`vhd restore <save name> <backup>` restores one: the world restarts onto it once
no players are online, or now with `vhd apply --disconnect-players`. The save it
replaces is kept until the restored one loads, and put back if it loads empty.
`vhd status` shows the restore and how it ended. Asking for another backup
before then replaces the restore.

To bring a 1.0+ world in, add it to the manifest, put its save folder, named for
its save name, alone in a folder of the install folder, such as
`incoming/<save name>/`, and run the command below. The save must be readable by
others, and that folder and the install folder writable by you alone
(`chmod -R o+rX,go-w incoming` and `chmod go-w .`), or the import is refused.

```bash
docker compose run --rm vhd import <save name> incoming
```

The save is checked, kept as a backup and restored like one; a world that has
not started yet loads it at its first start, once `vhd apply` creates it.

To copy a backup out, the newest unless you name one, run:

```bash
docker compose run --rm vhd export <save name> [<backup>]
```

It lands in `exports/<save name>/<time>/`, in the layout the game reads, with
`<time>` the export's own time in UTC.

## Logs

Each world, each data-layer service and the control plane keep a log of their
own, as well as the one Docker keeps, of at most 16 MiB each.
`vhd logs <save name>` prints a world's newest 100 lines, or as many as
`--lines` says, up to 1000. `vhd logs intake`, `database`, `web-map`, `broker`
or `control-plane` prints that service's or the control plane's. A world whose
save name is a service's, such as `intake`, is reached with `--world`.

## A held world

`vhd status` shows a world as `held`, with the reason, when it fails world truth:
it loaded empty where it held objects or had a save, or the plugin never reported
a world that held objects before. A world with nothing to lose runs `unverified`
instead. The game stops before its first autosave, so nothing empty is saved over the
real world. A restart checks the world again, so fix the cause first:
`vhd logs <save name>` shows what the world's runtime saw. `docker ps`
names each world's container, and `docker volume ls` its data volume.

- **After a game update the plugin cannot load on:** download the `compose.yaml`
  of the release that fixes it over the install's own, and run `vhd apply`.
- **A missing or damaged save:** run `vhd backups <save name>` and
  `vhd restore <save name> <backup>` with the newest backup from before the
  damage. A held world has no players, so it restores at once.
- **A new world stopped during its first load:** its save directory holds only
  `_main.0.fwl2`, which looks like a save. Run `docker stop`, remove that file
  and its directory, and run `docker start`, and the game creates the world
  again. If `ls` shows anything but that one file, stop: it is a real save.

  ```bash
  docker run --rm -v <data volume>:/data busybox ls "/data/saves/worlds_local/<save name>"
  docker run --rm -v <data volume>:/data busybox rm "/data/saves/worlds_local/<save name>/_main.0.fwl2"
  docker run --rm -v <data volume>:/data busybox rmdir "/data/saves/worlds_local/<save name>"
  ```

## Building locally

Needs Linux, or WSL on Windows (the scripts use bash 4 and GNU tools), and
Docker with Buildx and Compose, `make`, `git`, `jq` and `curl`.

```bash
make accept
```

Builds the images with the definition CI uses, installs them through the
release compose file and runs acceptance against them: the install's world
downloads the dedicated server from Steam and must load with the plugin, which
can take up to 20 minutes. A telemetry batch sent from the world's container,
and the session the plugin starts when the world loads, must reach the database;
a synthetic player sent the same way must come back from the web map's
`GET /api/players`, and show as a marker on its page in a headless browser with
no error and no content security policy violation. The world must stop with a
save and back it up, come back from that backup through `vhd restore` once its
save is damaged, and refuse an incomplete `vhd import` with its save left as it
was; its `vhd export`, imported into a second install before that install's
first `vhd apply`, must load there with its objects. It uses ports away from the
defaults, so it never meets an install on them.

```bash
make plugin
```

Builds the plugin into `dist/plugin` and tests its telemetry against intake's
contract. The build downloads the dedicated server to compile against its
assemblies, and ships none of its files.

## Contributing

Start with [AGENTS.md](AGENTS.md). Its rules apply to people as much as to
agents.

## License

[MIT](LICENSE).

---

Valhallowed is not affiliated with or endorsed by Iron Gate. Valheim is a
trademark of Iron Gate AB.
