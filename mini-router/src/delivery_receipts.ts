/** Durable completion evidence between the ACP turn result and MySQL acknowledgement. */
import { randomUUID } from "node:crypto";
import { mkdir, open, readFile, rename, unlink } from "node:fs/promises";
import { join } from "node:path";

function eventIds(ids: number[]): number[] {
  if (!ids.length || ids.some((id) => !Number.isSafeInteger(id) || id <= 0)) {
    throw new Error("delivery receipt needs positive safe event IDs");
  }
  return [...new Set(ids)].sort((a, b) => a - b);
}

export class DeliveryReceipts {
  constructor(private readonly directory: string) {}

  private path(batchId: string): string {
    if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(batchId)) {
      throw new Error("invalid delivery ID");
    }
    return join(this.directory, batchId + ".json");
  }

  async record(batchId: string, ids: number[], completedAt: number): Promise<void> {
    const path = this.path(batchId);
    const record = { version: 1, batchId, ids: eventIds(ids), completedAt };
    if (!Number.isFinite(completedAt) || completedAt < 0) throw new Error("invalid completion timestamp");
    await mkdir(this.directory, { recursive: true, mode: 0o700 });
    const temporary = path + "." + randomUUID() + ".tmp";
    try {
      const file = await open(temporary, "wx", 0o600);
      try {
        await file.writeFile(JSON.stringify(record) + "\n");
        await file.sync();
      } finally {
        await file.close();
      }
      await rename(temporary, path);
      // Windows cannot fsync directory handles; production Linux seals the entry.
      if (process.platform !== "win32") {
        const directory = await open(this.directory, "r");
        try { await directory.sync(); } finally { await directory.close(); }
      }
    } catch (error) {
      await unlink(temporary).catch(() => undefined);
      throw error;
    }
  }

  async read(batchId: string, ids: number[]): Promise<number | null> {
    let text: string;
    try {
      text = await readFile(this.path(batchId), "utf8");
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === "ENOENT") return null;
      throw error;
    }
    const record = JSON.parse(text) as { version?: unknown; batchId?: unknown; ids?: unknown; completedAt?: unknown };
    const expected = eventIds(ids);
    if (record.version !== 1 || record.batchId !== batchId || !Array.isArray(record.ids)
        || record.ids.length !== expected.length || record.ids.some((id, index) => id !== expected[index])
        || typeof record.completedAt !== "number" || !Number.isFinite(record.completedAt) || record.completedAt < 0) {
      throw new Error("completion receipt does not match the stored batch");
    }
    return record.completedAt;
  }

  async forget(batchId: string): Promise<void> {
    await unlink(this.path(batchId)).catch((error: NodeJS.ErrnoException) => {
      if (error.code !== "ENOENT") throw error;
    });
  }
}
