// Run each request in a new process, just as the host does.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const root = new URL("../", import.meta.url);
const pkg = JSON.parse(readFileSync(new URL("package.json", root), "utf8"));
const manifest = JSON.parse(readFileSync(new URL("aamio-addon.json", root), "utf8"));
const script = fileURLToPath(new URL("process.js", root));
const tool = "aamio_addon_" + manifest.name + "_wave";

function call(request, code = 0) {
  const input = typeof request === "string" ? request : JSON.stringify(request);
  const child = spawnSync(process.execPath, [script], { input, encoding: "utf8", timeout: 10000 });
  assert.ifError(child.error);
  assert.equal(child.status, code, child.stderr + child.stdout);
  assert.equal(child.stderr, "");
  const said = JSON.parse(child.stdout);
  assert.deepEqual(said, { result: said.result, exit_code: code, is_error: code !== 0 });
  if (code) {
    assert.equal(said.result.status, "invalid");
    assert.ok(said.result.fix);
  }
  return said.result;
}

function wave(to, kind = "command") {
  return { aamio_addon: 2, kind, name: kind === "command" ? "wave" : tool, arguments: { to } };
}

test("the npm package declares and ships the manifest and Node process", () => {
  assert.equal(pkg.name, "aamio-" + manifest.name);
  assert.equal(pkg.version, manifest.version);
  assert.equal(pkg.aamioAddon, "./aamio-addon.json");
  assert.equal(manifest.process.node, "process.js");
  assert.equal(manifest.tools[0].name, tool);
  for (const file of ["aamio-addon.json", "process.js"]) assert.ok(pkg.files.includes(file));
  for (const file of pkg.files) assert.ok(existsSync(new URL(file, root)), file);
});

test("enable gets a probe that agrees with the manifest", () => {
  assert.deepEqual(call({ aamio_addon: 2, kind: "probe" }),
    { ok: true, name: manifest.name, version: manifest.version, aamio_addon: 2 });
});

test("command and tool both greet the caller", () => {
  for (const kind of ["command", "tool"]) assert.deepEqual(call(wave("Bjørn", kind)), { hello: "Bjørn" });
});

test("an omitted, null or empty name gets the default", () => {
  for (const to of [undefined, null, ""]) assert.deepEqual(call(wave(to)), { hello: "world" });
});

test("64 Unicode code points fit and 65 do not", () => {
  const to = "🐝".repeat(64);
  assert.deepEqual(call(wave(to)), { hello: to });
  assert.equal(call(wave(to + "🐝", "tool"), 2).reason, "invalid_to");
});

test("a wrong type is refused, even if it is falsy", () => {
  for (const to of [0, false, [], {}]) assert.equal(call(wave(to), 2).reason, "invalid_to");
});

test("a tool cannot be called as a command or the other way round", () => {
  assert.equal(call({ ...wave("Kari"), name: tool }, 2).reason, "unknown_call");
  assert.equal(call({ ...wave("Kari", "tool"), name: "wave" }, 2).reason, "unknown_call");
});

test("malformed JSON and the wrong contract both give a structured refusal", () => {
  for (const body of ["{", null, { aamio_addon: 3 }]) assert.equal(call(body, 2).reason, "not_contract_2");
});
