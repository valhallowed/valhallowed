import assert from "node:assert/strict";
import { mkdtempSync, readdirSync, readFileSync, statSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { DROP_REPORT_MS, FileLog, type Files, RETRY_MS } from "../server/filelog.js";

function folder(): string {
  return mkdtempSync(join(tmpdir(), "vhd-filelog-"));
}

test("a line is one event and the file is readable by every user", async () => {
  const path = join(folder(), "child.log");
  const log = new FileLog(path, "vhd-web-map");

  log.write("a render failed\nError: first line");
  log.write("serving on 8456");
  await log.close();

  const lines = readFileSync(path, "utf8").split("\n");
  assert.match(lines[0] ?? "", /^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} vhd-web-map a render failed\\nError: first line$/);
  assert.match(lines[1] ?? "", / vhd-web-map serving on 8456$/);
  assert.equal(lines.length, 3);
  assert.equal(statSync(path).mode & 0o777, 0o644);
});

test("a log file rotates at its bound and keeps one before it", async () => {
  const dir = folder();
  const path = join(dir, "child.log");
  const log = new FileLog(path, "vhd-web-map", () => undefined, undefined, 1000);

  for (let number = 0; number < 100; number += 1) {
    log.write(`event ${String(number).padStart(3, "0")} ${"x".repeat(40)}`);
    // One batch per line, as a steady trickle of requests would give.
    await log.flush();
  }
  await log.close();

  assert.deepEqual(readdirSync(dir).sort(), ["child.log", "child.log.1"]);
  assert.ok(statSync(path).size <= 1000);
  assert.ok(statSync(`${path}.1`).size <= 1000);
  assert.match(readFileSync(path, "utf8"), /event 099/);
  assert.equal(statSync(`${path}.1`).mode & 0o777, 0o644);
});

test("a folder that cannot be written warns once and costs only the file", async () => {
  const warned: string[] = [];
  const log = new FileLog(join(folder(), "missing", "child.log"), "vhd-web-map", (line) => warned.push(line));

  for (let number = 0; number < 3; number += 1) {
    log.write(`line ${number}`);
    await log.flush();
  }

  assert.equal(warned.length, 1);
  assert.match(warned[0] ?? "", /cannot be written .*logging to Docker only$/);
});

test("a stalled file never holds up a writer, and the lines it dropped are counted and reported", async () => {
  let release: () => void = () => undefined;
  const released = new Promise<void>((resolve) => {
    release = resolve;
  });
  const written: string[] = [];
  let first = true;
  const stalled: Files = {
    async open() {
      return {
        size: 0,
        async write(text) {
          if (first) {
            first = false;
            await released;
          }
          written.push(text);
        },
        async close() {},
      };
    },
    async rename() {},
  };
  let now = 0;
  const warned: string[] = [];
  const log = new FileLog("child.log", "vhd-web-map", (line) => warned.push(line), stalled, 1 << 20, 5, () => now);

  const began = Date.now();
  for (let number = 0; number < 100; number += 1) {
    log.write(`line ${number}`);
  }
  assert.ok(Date.now() - began < 1000);
  assert.deepEqual(warned, ["the log file is behind; dropping its lines, and logging to Docker"]);

  now = DROP_REPORT_MS;
  release();
  await log.flush();
  log.write("after");
  await log.flush();

  const lines = written.join("").trimEnd().split("\n");
  // The first line, held by the stall, then the five the queue kept, then the count of the rest.
  assert.equal(lines.filter((line) => / line \d+$/.test(line)).length, 6);
  assert.match(lines.find((line) => line.endsWith("log lines dropped")) ?? "", / 94 log lines dropped$/);
  assert.match(lines.at(-1) ?? "", / after$/);
});

test("a stop gives up on a file that hangs once its wait is over, close included", async () => {
  const stuck: Files = {
    async open() {
      return { size: 0, write: () => new Promise<void>(() => undefined), close: () => new Promise<void>(() => undefined) };
    },
    async rename() {},
  };
  const log = new FileLog("child.log", "vhd-web-map", () => undefined, stuck);
  log.write("never written");

  assert.equal(await log.flush(20), false);
  const began = Date.now();
  await log.close(50);
  assert.ok(Date.now() - began < 1000);
});

/** A disk in memory: each file's text by path, and how a write or a rename should fail. */
function memory(): Files & { text: Map<string, string>; failWrites: number; failRename: boolean } {
  const disk = {
    text: new Map<string, string>(),
    failWrites: 0,
    failRename: false,
    async open(path: string) {
      const size = Buffer.byteLength(disk.text.get(path) ?? "", "utf8");
      disk.text.set(path, disk.text.get(path) ?? "");
      return {
        size,
        async write(text: string) {
          if (disk.failWrites > 0) {
            disk.failWrites -= 1;
            throw new Error("disk gone");
          }
          disk.text.set(path, (disk.text.get(path) ?? "") + text);
        },
        async close() {},
      };
    },
    async rename(from: string, to: string) {
      if (disk.failRename) {
        throw new Error("rename refused");
      }
      disk.text.set(to, disk.text.get(from) ?? "");
      disk.text.delete(from);
    },
  };
  return disk;
}

test("a batch larger than the bound starts a new file wherever the next line would pass it", async () => {
  const disk = memory();
  const log = new FileLog("child.log", "vhd-web-map", () => undefined, disk, 200, 10_000, () => 0);

  // All queued at once, as after a stall: one batch.
  for (let number = 0; number < 30; number += 1) {
    log.write(`event ${String(number).padStart(2, "0")}`);
  }
  await log.close();

  const current = disk.text.get("child.log") ?? "";
  const before = disk.text.get("child.log.1") ?? "";
  assert.ok(Buffer.byteLength(current) <= 200 && Buffer.byteLength(before) <= 200);
  const kept = (before + current).trimEnd().split("\n").map((line) => line.slice(-8));
  assert.deepEqual(kept, Array.from({ length: kept.length }, (_, i) => `event ${30 - kept.length + i}`));
});

test("a line over the bound has a file to itself", async () => {
  const disk = memory();
  const log = new FileLog("child.log", "vhd-web-map", () => undefined, disk, 100, 10_000, () => 0);

  log.write("short");
  log.write("x".repeat(300));
  log.write("after");
  await log.close();

  assert.match(disk.text.get("child.log.1") ?? "", /^\S+ \S+ vhd-web-map x{300}\n$/);
  assert.match(disk.text.get("child.log") ?? "", / after\n$/);
});

test("a file that cannot start a new one is written on past its bound, and says so once", async () => {
  const disk = memory();
  disk.failRename = true;
  const warned: string[] = [];
  const log = new FileLog("child.log", "vhd-web-map", (line) => warned.push(line), disk, 100, 10_000, () => 0);

  for (let number = 0; number < 10; number += 1) {
    log.write(`event ${number}`);
    await log.flush();
  }
  await log.close();

  assert.equal((disk.text.get("child.log") ?? "").trimEnd().split("\n").length, 10);
  assert.equal(warned.length, 1);
  assert.match(warned[0] ?? "", /cannot start a new file/);
});

test("after a failed write the file is left alone a while, and the lines it missed are counted", async () => {
  const disk = memory();
  disk.failWrites = 1;
  let now = 0;
  const warned: string[] = [];
  const log = new FileLog("child.log", "vhd-web-map", (line) => warned.push(line), disk, 1 << 20, 10_000, () => now);

  log.write("lost");
  await log.flush();
  log.write("also lost, while it is left alone");
  now = Math.max(RETRY_MS, DROP_REPORT_MS);
  log.write("written");
  await log.close();

  const lines = (disk.text.get("child.log") ?? "").trimEnd().split("\n");
  // The count follows the line its batch began with, as in the Python children's files.
  assert.equal(lines.length, 2);
  assert.match(lines[0] ?? "", / written$/);
  assert.match(lines[1] ?? "", / 2 log lines dropped$/);
  assert.equal(warned.length, 1);
});

test("the lines queued during a failed write are dropped and counted, not tried at once", async () => {
  const disk = memory();
  disk.failWrites = 1;
  let now = 0;
  const log = new FileLog("child.log", "vhd-web-map", () => undefined, disk, 1 << 20, 10_000, () => now);

  log.write("lost");
  log.write("queued while the first batch fails");
  await log.flush();
  assert.equal(disk.text.get("child.log") ?? "", "");
  now = Math.max(RETRY_MS, DROP_REPORT_MS);
  log.write("written");
  await log.close();

  const lines = (disk.text.get("child.log") ?? "").trimEnd().split("\n");
  assert.equal(lines.length, 2);
  assert.match(lines[0] ?? "", / written$/);
  assert.match(lines[1] ?? "", / 2 log lines dropped$/);
});

test("a close counts the lines dropped since the last count, and takes no line after it", async () => {
  const disk = memory();
  const log = new FileLog("child.log", "vhd-web-map", () => undefined, disk, 1 << 20, 1, () => 0);

  // The first leaves the queue as its batch starts; the second waits in it, and the third finds it full.
  log.write("first");
  log.write("second");
  log.write("dropped behind a full queue");
  await log.close();
  log.write("after the close");
  await log.flush();

  const lines = (disk.text.get("child.log") ?? "").trimEnd().split("\n");
  const texts = lines.map((line) => line.replace(/^\S+ \S+ vhd-web-map /, ""));
  assert.deepEqual(texts, ["first", "second", "1 log lines dropped"]);
});

test("a file whose writes are done but whose close hangs holds up a stop no longer than its wait", async () => {
  const closing: Files = {
    async open() {
      return { size: 0, async write() {}, close: () => new Promise<void>(() => undefined) };
    },
    async rename() {},
  };
  const log = new FileLog("child.log", "vhd-web-map", () => undefined, closing);
  log.write("written");

  const began = Date.now();
  await log.close(50);
  assert.ok(Date.now() - began < 1000);
});

test("a count whose batch fails is kept, and given with the next", async () => {
  const disk = memory();
  let now = 0;
  const log = new FileLog("child.log", "vhd-web-map", () => undefined, disk, 1 << 20, 1, () => now);

  // Three lines with a queue of one: the third is dropped, and counted.
  log.write("first");
  log.write("second");
  log.write("dropped");
  await log.flush();
  // The count rides the next batch, which fails: the count and that batch's line are both lost lines.
  now = DROP_REPORT_MS;
  disk.failWrites = 1;
  log.write("lost");
  await log.flush();
  now += Math.max(RETRY_MS, DROP_REPORT_MS);
  log.write("written");
  await log.close();

  const texts = (disk.text.get("child.log") ?? "").trimEnd().split("\n").map((line) => line.replace(/^\S+ \S+ vhd-web-map /, ""));
  assert.deepEqual(texts, ["first", "second", "written", "2 log lines dropped"]);
});
