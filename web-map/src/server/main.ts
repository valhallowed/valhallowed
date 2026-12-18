// The web map service, run by tini as its container's init. It serves its page from the moment it
// starts, and reports status once a generation arrives, adopting each new one in place. The live
// players need the database: until the web map reaches it its state is `starting`, after a read
// fails it is `failing`, and in both the players answer 503, while the page, /build, which the
// healthcheck reads, /api/worlds and the worlds' renders, which need no database, are served all
// the same.

import { createServer } from "node:http";
import { join } from "node:path";
import { Adopter, Reader } from "./documents.js";
import { FileLog, LOG_FILE } from "./filelog.js";
import { MapRenders, metaValidator } from "./mapexport.js";
import { readPalette } from "./palette.js";
import { Players } from "./players.js";
import { assets, handler } from "./routes.js";
import { report, Reporter, SERVICE, withProblems } from "./status.js";

// Where the web map listens on the install network; vhd apply publishes it on the manifest's
// web_map.port (control's layout.WEB_MAP_PORT).
const PORT = 8456;
const GENERATION = "/generation";
const CONTRACTS = "/opt/vhd/contracts";
const PUBLIC = "/opt/vhd/web-map/public";
const PAGE = "/opt/vhd/web-map/page";
const LEAFLET = "/opt/vhd/web-map/node_modules/leaflet/dist";
const DESIGN = "/opt/vhd/design";
// The web map's own folder of the install's logs volume (docs/architecture.md, Logs).
const LOGS = "/logs";
const POLL_MS = 1000;
// A slow or idle client cannot hold a connection open, and no flood of them exhausts the process.
const HEADERS_TIMEOUT_MS = 10_000;
const REQUEST_TIMEOUT_MS = 30_000;
const MAX_CONNECTIONS = 256;

const file = new FileLog(join(LOGS, LOG_FILE), `vhd-${SERVICE}`);

function log(line: string): void {
  process.stdout.write(`vhd-${SERVICE} ${line}\n`);
  file.write(line);
}

const reader = new Reader(SERVICE, GENERATION, CONTRACTS);
const reporter = new Reporter(log);
const held = new Adopter(reader, log);
const players = new Players(log);
const renders = new MapRenders(metaValidator(CONTRACTS), readPalette(join(DESIGN, "tokens.css")), log);
let reportedAt = Number.NEGATIVE_INFINITY;

async function tick(): Promise<void> {
  held.adopt();
  const documents = held.documents;
  if (documents !== undefined) {
    players.adopt(documents);
    await players.tick();
    renders.adopt(documents);
    // Not awaited: a render takes a while, and status and players go on meanwhile.
    renders.poll().catch((error: unknown) => log(`world render pass failed: ${String(error)}`));
  }
  if (documents === undefined || Date.now() - reportedAt < documents.generation.status_interval_s * 1000) {
    return;
  }
  reportedAt = Date.now();
  const { state, reason } = players.status();
  const status = withProblems(state, reason, renders.problems());
  await reporter.send(documents.generation.status_url, report(documents.number, status.state, status.reason));
}

const server = createServer(
  { headersTimeout: HEADERS_TIMEOUT_MS, requestTimeout: REQUEST_TIMEOUT_MS },
  handler(process.env.VHD_BUILD ?? "unknown", assets({ public: PUBLIC, page: PAGE, leaflet: LEAFLET, design: DESIGN }), () => players.read(), renders),
);
server.maxConnections = MAX_CONNECTIONS;
server.listen(PORT, () => log(`serving on ${PORT}`));

let running = true;
const timer = setInterval(() => {
  if (running) {
    tick().catch((error: unknown) => log(`status pass failed: ${String(error)}`));
  }
}, POLL_MS);

function stop(): void {
  // A second signal while it stops changes nothing.
  if (!running) {
    return;
  }
  running = false;
  clearInterval(timer);
  server.close(() => {
    players
      .end()
      .finally(() => file.close())
      .finally(() => process.exit(0));
  });
}
process.on("SIGTERM", stop);
process.on("SIGINT", stop);
