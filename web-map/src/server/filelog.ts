// The web map's log file, beside its log to Docker (docs/architecture.md, Logs). Lines wait in a
// bounded queue and are written one batch at a time, off the request path, so a disk that hangs
// can only cost file lines, never hold up a request. A file that cannot be written warns once to
// standard error, which Docker keeps, and the web map goes on.

import { chmod, open, rename, type FileHandle } from "node:fs/promises";

// A log file this big is closed, and a new one starts; one before it, this name and ".1", is kept.
export const LOG_FILE_MAX_BYTES = 8 * 1024 * 1024;
// The file's name in the web map's folder; the control plane reads it by this name.
export const LOG_FILE = "child.log";
// Lines waiting for the file; one more is dropped, and counted.
export const QUEUE_MAX = 10_000;
// The file says at most this often that lines were dropped.
export const DROP_REPORT_MS = 60_000;
// How long a stop waits for the file to take what is queued.
export const FLUSH_WAIT_MS = 2_000;
// Readable by any user: the control plane reads the files its children write, and runs as the
// install folder's owner, not as the children's user.
const FILE_MODE = 0o644;

/** What the log file is written through; the tests stand in for the disk. */
export interface Files {
  open(path: string): Promise<{ size: number; write(text: string): Promise<void>; close(): Promise<void> }>;
  rename(from: string, to: string): Promise<void>;
}

export const disk: Files = {
  async open(path) {
    const handle: FileHandle = await open(path, "a", FILE_MODE);
    try {
      // The mode open gives is narrowed by the umask.
      await chmod(path, FILE_MODE);
      const { size } = await handle.stat();
      return {
        size,
        write: async (text) => {
          await handle.appendFile(text, "utf8");
        },
        close: () => handle.close(),
      };
    } catch (error) {
      await handle.close();
      throw error;
    }
  },
  rename: (from, to) => rename(from, to),
};

/** The time a line is written at, as the Python children write theirs: 2026-12-18 12:34:56,789. */
function stamp(at: Date): string {
  return at.toISOString().replace("T", " ").replace(".", ",").slice(0, 23);
}

/** One line, one event: a line's own newlines are escaped. */
function oneEvent(line: string): string {
  return line.replaceAll("\r", "\\r").replaceAll("\n", "\\n");
}

export class FileLog {
  private readonly queue: string[] = [];
  private dropped = 0;
  private warnedDrop = false;
  private warnedWrite = false;
  private reportedAt: number;
  private file: Awaited<ReturnType<Files["open"]>> | undefined;
  private writing: Promise<void> | undefined;

  constructor(
    private readonly path: string,
    private readonly prefix: string,
    private readonly warn: (line: string) => void = (line) => process.stderr.write(`${line}\n`),
    private readonly files: Files = disk,
    private readonly maxBytes: number = LOG_FILE_MAX_BYTES,
    private readonly capacity: number = QUEUE_MAX,
    private readonly now: () => number = Date.now,
  ) {
    this.reportedAt = now();
  }

  /** Queue a line for the file, never waiting: a full queue drops it, and counts it. */
  write(line: string): void {
    if (this.queue.length >= this.capacity) {
      this.dropped += 1;
      if (!this.warnedDrop) {
        this.warnedDrop = true;
        this.warn("the log file is behind; dropping its lines, and logging to Docker");
      }
      return;
    }
    this.queue.push(`${stamp(new Date(this.now()))} ${this.prefix} ${oneEvent(line)}\n`);
    this.kick();
  }

  /** Start the writer unless it runs: one batch is written at a time. A line queued as it ends starts it again. */
  private kick(): void {
    if (this.writing !== undefined) {
      return;
    }
    this.writing = this.drain().finally(() => {
      this.writing = undefined;
      if (this.queue.length > 0) {
        this.kick();
      }
    });
  }

  /** Wait, at most waitMs, for the file to take what is queued. */
  async flush(waitMs: number = FLUSH_WAIT_MS): Promise<void> {
    let timer: NodeJS.Timeout | undefined;
    const late = new Promise<void>((resolve) => {
      timer = setTimeout(resolve, waitMs);
    });
    try {
      while (this.writing !== undefined) {
        const settled = await Promise.race([this.writing.then(() => true), late.then(() => false)]);
        if (!settled) {
          return;
        }
      }
    } finally {
      clearTimeout(timer);
    }
  }

  /** Flush, as flush does, then close the file. */
  async close(waitMs: number = FLUSH_WAIT_MS): Promise<void> {
    await this.flush(waitMs);
    await this.drop();
  }

  private async drain(): Promise<void> {
    while (this.queue.length > 0) {
      if (this.dropped > 0 && this.now() - this.reportedAt >= DROP_REPORT_MS) {
        this.reportedAt = this.now();
        this.queue.push(`${stamp(new Date(this.now()))} ${this.prefix} ${this.dropped} log lines dropped\n`);
        this.dropped = 0;
      }
      const batch = this.queue.splice(0, this.queue.length).join("");
      try {
        await this.append(batch);
      } catch (error) {
        await this.drop();
        if (!this.warnedWrite) {
          this.warnedWrite = true;
          this.warn(`the log file ${this.path} cannot be written (${String(error)}); logging to Docker only`);
        }
      }
    }
  }

  private async append(text: string): Promise<void> {
    const bytes = Buffer.byteLength(text, "utf8");
    this.file ??= await this.files.open(this.path);
    if (this.file.size > 0 && this.file.size + bytes > this.maxBytes) {
      await this.drop();
      await this.files.rename(this.path, `${this.path}.1`);
      this.file = await this.files.open(this.path);
    }
    await this.file.write(text);
    this.file.size += bytes;
  }

  private async drop(): Promise<void> {
    const file = this.file;
    this.file = undefined;
    await file?.close().catch(() => undefined);
  }
}
