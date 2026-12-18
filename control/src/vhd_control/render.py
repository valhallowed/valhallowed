"""The install's compose file, rendered by vhd apply from the generation and the release's images.

Every bind mount names a host path, because the Compose that runs this file runs inside
vhd and hands the paths to the host's Docker.
"""

import posixpath
from dataclasses import dataclass

from vhd_control import layout
from vhd_control.reconcile import Generation, last_port, web_map_export

# The release's images, by their keys in compose.yaml's x-vhd block.
CONTROL_PLANE_IMAGE = "control-plane"
GAME_RUNTIME_IMAGE = "game-runtime"
DATA_LAYER_IMAGE = "data-layer"
WEB_MAP_IMAGE = "web-map"
IMAGES = (CONTROL_PLANE_IMAGE, GAME_RUNTIME_IMAGE, DATA_LAYER_IMAGE, WEB_MAP_IMAGE)
STOP_GRACE = "300s"
# Long enough for the database to stop cleanly, so its next start needs no recovery.
DATABASE_STOP_GRACE = "60s"
DATABASE_VOLUME = "database-data"
# No container VHD runs needs a Linux capability or a way to gain one.
LOCKED_DOWN = {"cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"]}
# Docker's local driver rotates by default, so no container's log can fill the host's disk.
LOGGING = {"logging": {"driver": "local"}}
NOTE = "Rendered by vhd apply from manifest.toml and the release's compose.yaml. vhd apply rewrites it."


def data_volume(child_id: str) -> str:
    """The name of a world's data volume in the compose file; Compose prefixes the project's."""
    return f"{child_id}-data"


def backups_folder(path: str, host: "Host") -> str:
    """The backups folder on the host: the manifest's path, as a generation or the settings carry
    it, against the install folder unless it is absolute."""
    return posixpath.normpath(posixpath.join(host.install, path))


@dataclass(frozen=True)
class Host:
    """What vhd apply learned about the install from Docker."""

    project: str
    install: str
    owner: tuple[int, int]
    images: dict[str, str]


def render(generation: Generation, host: Host) -> dict[str, object]:
    control_plane = host.images[CONTROL_PLANE_IMAGE]
    install = {"type": "bind", "source": host.install, "target": str(layout.INSTALL)}
    generations = {"type": "volume", "source": layout.GENERATIONS_VOLUME, "target": str(layout.GENERATIONS)}
    control = {"type": "volume", "source": layout.CONTROL_VOLUME, "target": str(layout.CONTROL_DIR)}
    logs = {"type": "volume", "source": layout.LOGS_VOLUME}
    services: dict[str, object] = {
        layout.CONTROL_PLANE: {
            "image": control_plane,
            "command": ["daemon"],
            # The install folder's owner, so the secrets file can stay readable by its owner alone.
            "user": f"{host.owner[0]}:{host.owner[1]}",
            "restart": "unless-stopped",
            **LOCKED_DOWN,
            **LOGGING,
            "networks": [layout.INSTALL_NETWORK],
            "volumes": [
                {**install, "read_only": True},
                generations,
                control,
                # Every child's log folder, read-only: it serves them with no Docker socket (G13).
                {**logs, "target": str(layout.INSTALL_LOGS), "read_only": True},
            ],
        },
        # Named, so --remove-orphans never removes the one-shot running this file. Only
        # compose.yaml's definition, with Docker's socket, ever runs.
        "vhd": {"image": control_plane, "profiles": ["tools"]},
    }
    volumes: dict[str, object] = {layout.GENERATIONS_VOLUME: {}, layout.CONTROL_VOLUME: {}, layout.LOGS_VOLUME: {}}
    for cid, child in sorted(generation.children.items()):
        first, last = child.port, last_port(child.port)
        services[cid] = {
            "image": host.images[GAME_RUNTIME_IMAGE],
            "restart": "unless-stopped",
            # Longer than the supervisor's own stop timeout, so it can kill the game, back up the
            # save it stopped with, and exit before Docker kills the container.
            "stop_grace_period": STOP_GRACE,
            **LOCKED_DOWN,
            **LOGGING,
            "networks": [layout.INSTALL_NETWORK],
            "ports": [f"{first}-{last}:{first}-{last}/udp"],
            # The world's own limits; the data layer's containers have none.
            "mem_limit": generation.limits[cid].memory_b,
            # Equal to the limit, so the container has no swap beyond it.
            "memswap_limit": generation.limits[cid].memory_b,
            "cpus": generation.limits[cid].cpus,
            "volumes": [
                {
                    **generations,
                    "target": "/generation",
                    "read_only": True,
                    "volume": {"subpath": f"{cid}/{child.port}"},
                },
                {"type": "volume", "source": data_volume(cid), "target": "/data"},
                # Its own folder of the logs alone, which it alone writes.
                {**logs, "target": str(layout.LOGS), "volume": {"subpath": cid}},
                # Its own folder of the backups alone, so no world reaches another's.
                {
                    "type": "bind",
                    "source": posixpath.join(backups_folder(generation.backups, host), cid),
                    "target": str(layout.BACKUPS),
                },
            ],
        }
        volumes[data_volume(cid)] = {}
    # The data layer's services, on the install network. Only the web map's port is published, on
    # the host port its service carries (G9).
    for name, spec in sorted(generation.services.items()):
        mounts: list[dict[str, object]] = [
            {**generations, "target": "/generation", "read_only": True, "volume": {"subpath": name}},
            # Its own folder of the logs alone, which it alone writes.
            {**logs, "target": str(layout.LOGS), "volume": {"subpath": name}},
        ]
        service: dict[str, object] = {
            "image": host.images[DATA_LAYER_IMAGE],
            "command": [name],
            "restart": "unless-stopped",
            **LOCKED_DOWN,
            **LOGGING,
            "networks": [layout.INSTALL_NETWORK],
            "volumes": mounts,
        }
        if name == layout.WEB_MAP:
            # Its own image, which runs the web map alone (G19).
            service["image"] = host.images[WEB_MAP_IMAGE]
            del service["command"]
            service["ports"] = [f"{spec.port}:{layout.WEB_MAP_PORT}"]
            # Each world's map export, read-only: Compose mounts only the subpath, so the world's
            # runtime state and secrets never reach the web map.
            mounts.extend(
                {
                    "type": "volume",
                    "source": data_volume(cid),
                    "target": str(web_map_export(cid)),
                    "read_only": True,
                    "volume": {"subpath": layout.MAP_EXPORT},
                }
                for cid in spec.mounts
            )
        if name == layout.DATABASE:
            service["stop_grace_period"] = DATABASE_STOP_GRACE
            mounts.append({"type": "volume", "source": DATABASE_VOLUME, "target": "/data"})
            volumes[DATABASE_VOLUME] = {}
        services[name] = service
    return {
        "name": host.project,
        "x-vhd-generated": NOTE,
        "services": services,
        "networks": {layout.INSTALL_NETWORK: {}},
        "volumes": volumes,
    }
