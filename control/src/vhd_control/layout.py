"""Names and paths an install's containers share."""

from pathlib import Path, PurePosixPath

# The control plane's Compose service, which every child reaches on the install network.
CONTROL_PLANE = "control-plane"
# Where every child sends status (B1). Internal to the install network.
STATUS_PORT = 9457
# The data layer's services (G14), by their Compose service names, which Docker's DNS answers to.
DATABASE = "database"
INTAKE = "intake"
WEB_MAP = "web-map"
BROKER = "broker"
SERVICES = (DATABASE, INTAKE, WEB_MAP, BROKER)
# Where each service listens on the install network. Only the web map's port is published, on
# the host port the manifest names (G9).
DATABASE_PORT = 5432
INTAKE_PORT = 9458
WEB_MAP_PORT = 8456
BROKER_PORT = 9459
# The directory the plugin writes each world's map export into, in the world's data volume (B12),
# and where the web map mounts each one read-only, one directory per world (B1). The runtime
# names the same directory in runtime/src/vhd_runtime/supervisor.py, Paths.map_export.
MAP_EXPORT = "map-export"
WEB_MAP_EXPORTS = PurePosixPath("/map-export")
# Where each world's runtime mounts its own folder of the install's backups.
BACKUPS = PurePosixPath("/backups")
# Where each child, a world's runtime or a data-layer service, mounts its own folder of the
# install's logs volume, named for the child. A world's supervisor names it in
# runtime/src/vhd_runtime/supervisor.py, Paths.logs.
LOGS = PurePosixPath("/logs")
# The database the services share, and the role each service signs in as.
DATABASE_NAME = "vhd"
INTAKE_ROLE = "intake"
WEB_MAP_ROLE = "web_map"
BROKER_ROLE = "broker"
# The install folder, read-only in the control plane, read-write in vhd.
INSTALL = Path("/install")
# The generations volume: one directory per child, which mounts only its own.
GENERATIONS = Path("/generations")
# Where the control plane mounts the whole logs volume, read-only: one folder per child.
INSTALL_LOGS = Path("/install-logs")
# The control API's socket, in a volume only the control plane and vhd mount.
CONTROL_DIR = Path("/run/vhd-control")
CONTROL_SOCKET = CONTROL_DIR / "control.sock"
# The control plane's own log, in its own volume: it mounts every other child's folder read-only,
# so a folder of its own in the logs volume would need a second, writable mount of that volume.
CONTROL_LOG_FILE = CONTROL_DIR / "control-plane.log"
# The schemas the release ships, schema/ and contracts/, inside the control plane's image.
SCHEMAS = Path("/opt/vhd")
# Where Docker's socket appears in vhd, and only there.
DOCKER_SOCKET = "/var/run/docker.sock"
# The install's private network: every child and the control plane's status listener.
INSTALL_NETWORK = "install"
# Named volumes, which Compose prefixes with the project name.
GENERATIONS_VOLUME = "generations"
CONTROL_VOLUME = "control"
# One folder per child, named for it, each written by that child alone.
LOGS_VOLUME = "logs"
# In the install folder: the compose file the install runs, which vhd apply replaces with the
# next one only once Compose has run it, so it always names what last ran.
RENDERED = Path(".vhd") / "compose.json"
NEXT = Path(".vhd") / "compose.next.json"
