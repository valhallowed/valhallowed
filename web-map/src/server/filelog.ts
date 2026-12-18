// The web map's log file, beside its log to Docker (docs/architecture.md, Logs). Lines wait in a
// bounded queue and are written one batch at a time, off the request path, so a disk that hangs
// can only cost file lines, never hold up a request. A file that cannot be written warns once to
// standard error, which Docker keeps, and the web map goes on.

import { open, rename, type FileHandle } from "node:fs/promises";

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
// How long after a failed write the file is left alone; the lines meanwhile are dropped, and counted.
export const RETRY_MS = 10_000;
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
      await handle.chmod(FILE_MODE);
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

/** The time a line is written at, as the Python children write theirs: 2026-12-18 12:34:56,789. In
 * UTC, which is their local time too: every VHD container runs in UTC. */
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
  private warnedRotate = false;
  private closed = false;
  private reportedAt: number;
  private retryAt = Number.NEGATIVE_INFINITY;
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

  /** Queue a line for the file, never waiting. A full queue drops it, and counts it, as does a file
   * left alone after a failed write; once the log is closed, a line goes to Docker alone. */
  write(line: string): void {
    if (this.closed) {
      return;
    }
    if (this.now() < this.retryAt) {
      this.dropped += 1;
      return;
    }
    if (this.queue.length >= this.capacity) {
      this.dropped += 1;
      if (!this.warnedDrop) {
        this.warnedDrop = true;
        this.warn("the log file is behind; dropping its lines, and logging to Docker");
      }
      return;
    }
    this.queue.push(this.line(oneEvent(line)));
    this.kick();
  }

  /** Wait, at most waitMs, for the file to take what is queued. Whether it did. */
  async flush(waitMs: number = FLUSH_WAIT_MS): Promise<boolean> {
    let timer: NodeJS.Timeout | undefined;
    const late = new Promise<boolean>((resolve) => {
      timer = setTimeout(() => resolve(false), waitMs);
    });
    try {
      while (this.writing !== undefined) {
        if (!(await Promise.race([this.writing.then(() => true), late]))) {
          return false;
        }
      }
      return true;
    } finally {
      clearTimeout(timer);
    }
  }

  /** Take no more lines, say how many were dropped since the last count, and flush, then close the
   * file. A file that did not take its lines in time is left to close on its own: a disk that
   * hangs never holds up a stop past waitMs. */
  async close(waitMs: number = FLUSH_WAIT_MS): Promise<void> {
    this.closed = true;
    if (this.dropped > 0) {
      this.queue.push(this.line(`${this.dropped} log lines dropped`));
      this.dropped = 0;
      this.kick();
    }
    const began = Date.now();
    const closing = (await this.flush(waitMs)) ? this.drop() : undefined;
    if (closing === undefined) {
      void this.drop();
      return;
    }
    // The file's own close may hang as its writes can: it gets what is left of the wait.
    let timer: NodeJS.Timeout | undefined;
    const late = new Promise<void>((resolve) => {
      timer = setTimeout(resolve, Math.max(0, waitMs - (Date.now() - began)));
    });
    try {
      await Promise.race([closing, late]);
    } finally {
      clearTimeout(timer);
    }
  }

  private line(text: string): string {
    return `${stamp(new Date(this.now()))} ${this.prefix} ${text}\n`;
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

  private async drain(): Promise<void> {
    while (this.queue.length > 0) {
      // The count, should the batch carry one: its last line, which a failure puts back.
      let counted = 0;
      if (this.dropped > 0 && this.now() - this.reportedAt >= DROP_REPORT_MS) {
        this.reportedAt = this.now();
        this.queue.push(this.line(`${this.dropped} log lines dropped`));
        counted = this.dropped;
        this.dropped = 0;
      }
      const batch = this.queue.splice(0, this.queue.length);
      const progress = { written: 0 };
      try {
        await this.append(batch, progress);
      } catch (error) {
        // A write that fails part-way may leave its last line cut short in the file.
        const lost = batch.length - progress.written;
        this.dropped += counted > 0 ? lost - 1 + counted : lost;
        this.retryAt = this.now() + RETRY_MS;
        // The lines queued while it failed are not tried now either: the file is left alone.
        this.dropped += this.queue.length;
        this.queue.length = 0;
        await this.drop();
        if (!this.warnedWrite) {
          this.warnedWrite = true;
          this.warn(`the log file ${this.path} cannot be written (${String(error)}); logging to Docker only`);
        }
      }
    }
  }

  /** Write the lines, starting a new file wherever the next line would take this one past its
   * bound; a line over the bound alone has a file to itself. progress counts the lines written,
   * so a failure says how many were not. */
  private async append(lines: string[], progress: { written: number }): Promise<void> {
    let next = 0;
    let mayRotate = true;
    while (next < lines.length) {
      this.file ??= await this.files.open(this.path);
      const first = Buffer.byteLength(lines[next] ?? "", "utf8");
      if (this.file.size > 0 && this.file.size + first > this.maxBytes && mayRotate) {
        mayRotate = await this.rotate();
        continue;
      }
      let end = next + 1;
      let bytes = first;
      while (end < lines.length) {
        const more = Buffer.byteLength(lines[end] ?? "", "utf8");
        if (mayRotate && this.file.size + bytes + more > this.maxBytes) {
          break;
        }
        bytes += more;
        end += 1;
      }
      await this.file.write(lines.slice(next, end).join(""));
      this.file.size += bytes;
      next = end;
      progress.written = next;
    }
  }

  /** Close the file and keep it as the one before, so the next opens empty. Whether it could: a
   * file that cannot be renamed is written on, past its bound, until a later batch can. */
  private async rotate(): Promise<boolean> {
    await this.drop();
    try {
      await this.files.rename(this.path, `${this.path}.1`);
      return true;
    } catch (error) {
      if (!this.warnedRotate) {
        this.warnedRotate = true;
        this.warn(`the log file ${this.path} cannot start a new file (${String(error)}); writing on past its bound`);
      }
      return false;
    }
  }

  private async drop(): Promise<void> {
    const file = this.file;
    this.file = undefined;
    await file?.close().catch(() => undefined);
  }
}
