// Sync-order and failure tests of the real compiled writer through a POSIX
// filesystem model. Native receipt files/recovery are covered separately.
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { readFile } from "node:fs/promises";
import { posix } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const directory = "/durable/group/.delivery-receipts";
const chain = [directory, "/durable/group", "/durable", "/"];
const uuid = (number) => `00000000-0000-4000-8000-${String(number).padStart(12, "0")}`;

async function model(existing, platform = "linux") {
  const dirs = new Set(existing);
  const files = new Map();
  const trace = [];
  const counts = new Map();
  let fault = null;
  const fail = (operation, path) => {
    const key = `${operation}:${path}`;
    counts.set(key, (counts.get(key) ?? 0) + 1);
    if (fault?.operation === operation && fault.path === path && counts.get(key) === fault.at) {
      trace.push({ operation: `${operation}-failed`, path });
      throw Object.assign(new Error(`injected ${operation}: ${path}`), { code: "EIO" });
    }
  };
  const fs = {
    async mkdir(path) {
      const missing = [];
      let next = path;
      while (!dirs.has(next)) { missing.push(next); next = posix.dirname(next); }
      for (const entry of missing.reverse()) dirs.add(entry);
      trace.push({ operation: "mkdir", path, firstCreated: missing[0] ?? null });
      await Promise.resolve(); // Make concurrent callers observe an existing, not-yet-sealed path.
      return missing[0];
    },
    async open(path, mode) {
      const isDirectory = dirs.has(path);
      fail("open", path);
      trace.push({ operation: isDirectory ? "open-directory" : "open-file", path });
      if (!isDirectory && mode === "wx") files.set(path, "");
      return {
        async writeFile(text) { files.set(path, text); trace.push({ operation: "write", path }); },
        async sync() {
          await Promise.resolve();
          fail("sync", path);
          trace.push({ operation: isDirectory ? "sync-directory" : "sync-file", path });
        },
        async close() {
          fail("close", path);
          trace.push({ operation: "close", path });
        },
      };
    },
    async rename(from, to) {
      files.set(to, files.get(from)); files.delete(from);
      trace.push({ operation: "rename", path: to });
    },
    async unlink(path) {
      if (!files.delete(path)) throw Object.assign(new Error("not found"), { code: "ENOENT" });
    },
    async readFile(path) {
      if (!files.has(path)) throw Object.assign(new Error("not found"), { code: "ENOENT" });
      return files.get(path);
    },
  };
  const code = await readFile(new URL("../dist/delivery_receipts.js", import.meta.url), "utf8");
  const context = vm.createContext({ process: { platform } });
  const module = new vm.SourceTextModule(code, { context });
  const imports = {
    "node:crypto": { randomUUID },
    "node:path": { join: posix.join, resolve: posix.resolve, dirname: posix.dirname },
    "node:fs/promises": fs,
  };
  await module.link((name) => {
    const values = imports[name];
    if (!values) throw new Error(`unexpected import: ${name}`);
    return new vm.SyntheticModule(Object.keys(values), function () {
      for (const [key, value] of Object.entries(values)) this.setExport(key, value);
    }, { context });
  });
  await module.evaluate();
  return {
    writer: () => new module.namespace.DeliveryReceipts(directory), files, dirs, trace,
    inject(operation, path, at = 1) { fault = { operation, path, at }; counts.clear(); },
    clearFault() { fault = null; counts.clear(); },
  };
}

function assertProvisionedBeforeFiles(trace) {
  let files = 0;
  for (let index = 0; index < trace.length; index += 1) {
    if (trace[index].operation !== "open-file") continue;
    files += 1;
    const completed = new Set(trace.slice(0, index).filter((entry) => entry.operation === "sync-directory")
      .map((entry) => entry.path));
    for (const path of chain) assert.ok(completed.has(path), `file opened before sealing ${path}`);
  }
  assert.ok(files > 0);
}

async function scenario(name) {
  if (name === "fresh" || name === "existing") {
    const fixture = await model(name === "fresh" ? ["/", "/durable"] : chain);
    await fixture.writer().record(uuid(1), [1], 1234);
    assertProvisionedBeforeFiles(fixture.trace);
    assert.equal(fixture.files.size, 1);
    return fixture.trace;
  }
  if (name === "repeated") {
    const fixture = await model(["/", "/durable"]);
    const writer = fixture.writer();
    await writer.record(uuid(1), [1], 1234);
    fixture.trace.length = 0;
    await writer.record(uuid(2), [2], 1235);
    assertProvisionedBeforeFiles(fixture.trace);
    assert.equal(fixture.files.size, 2);
    return fixture.trace;
  }
  if (name === "concurrent") {
    const fixture = await model(["/", "/durable"]);
    await Promise.all([fixture.writer().record(uuid(1), [1], 1234),
                      fixture.writer().record(uuid(2), [2], 1235)]);
    assertProvisionedBeforeFiles(fixture.trace);
    assert.ok(fixture.trace.some((entry) => entry.operation === "mkdir" && entry.firstCreated === null));
    assert.equal(fixture.files.size, 2);
    return fixture.trace;
  }
  if (["open-fault", "sync-fault", "close-fault"].includes(name)) {
    const fixture = await model(["/", "/durable"]);
    fixture.inject(name.split("-")[0], "/durable/group");
    const writer = fixture.writer();
    await assert.rejects(writer.record(uuid(1), [1], 1234), /injected/);
    assert.equal(fixture.files.size, 0, "provisioning failed but a receipt/staging file was published");
    fixture.clearFault();
    fixture.trace.length = 0;
    // The failed call already created the path; existence must not skip sealing.
    await writer.record(uuid(1), [1], 1234);
    assertProvisionedBeforeFiles(fixture.trace);
    return fixture.trace;
  }
  if (name === "final-sync-fault") {
    const fixture = await model(chain);
    fixture.inject("sync", directory, 2);
    await assert.rejects(fixture.writer().record(uuid(1), [1], 1234), /injected/);
    assert.equal(fixture.files.size, 1, "post-rename failure should retain evidence, not invent rollback");
    assert.equal(JSON.parse([...fixture.files.values()][0]).batchId, uuid(1));
    return fixture.trace;
  }
  const fixture = await model(["/", "/durable"], "win32");
  await fixture.writer().record(uuid(1), [1], 1234);
  assert.equal(fixture.trace.some((entry) => entry.operation === "sync-directory"), false);
  assert.equal(fixture.files.size, 1);
  return fixture.trace;
}

if (process.argv[2] === "--directory-probe") {
  const trace = await scenario(process.argv[3]);
  console.log(JSON.stringify({ scenario: process.argv[3], trace, boundary: "synthetic filesystem; no physical crash test" }));
} else {
  for (const name of ["fresh", "existing", "repeated", "concurrent",
    "open-fault", "sync-fault", "close-fault", "final-sync-fault", "windows"]) {
    test(`receipt directory durability: ${name}`, () => {
      const child = spawnSync(process.execPath, ["--experimental-vm-modules", fileURLToPath(import.meta.url),
        "--directory-probe", name], { encoding: "utf8", timeout: 5000 });
      assert.equal(child.status, 0, child.stderr || String(child.error));
      const result = JSON.parse(child.stdout);
      assert.equal(result.scenario, name);
    });
  }
}
