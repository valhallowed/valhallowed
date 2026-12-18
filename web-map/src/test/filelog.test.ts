import assert from "node:assert/strict";
import { mkdtempSync, readdirSync, readFileSync, statSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { DROP_REPORT_MS, FileLog, type Files } from "../server/filelog.js";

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

test("a flush gives up once its wait is over", async () => {
  const stuck: Files = {
    async open() {
      return { size: 0, write: () => new Promise<void>(() => undefined), async close() {} };
    },
    async rename() {},
  };
  const log = new FileLog("child.log", "vhd-web-map", () => undefined, stuck);
  log.write("never written");

  const began = Date.now();
  await log.flush(50);
  assert.ok(Date.now() - began < 1000);
});
