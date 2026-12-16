// A real CLI and MCP server, a temporary identity, and only local requests.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { copyFileSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { test } from "node:test";

const root = new URL("../", import.meta.url);
const pkg = JSON.parse(readFileSync(new URL("package.json", root), "utf8"));
const manifest = JSON.parse(readFileSync(new URL("aamio-addon.json", root), "utf8"));
const name = manifest.name;
const tool = "aamio_addon_" + name + "_wave";
const checkout = process.env.AAMIO_JS_CHECKOUT;
const skip = checkout ? false : "set AAMIO_JS_CHECKOUT to a working aamio-js checkout";

function installed(t) {
  const bin = resolve(checkout, "bin", "aamio.js");
  const scratch = mkdtempSync(join(tmpdir(), "aamio template "));
  t.after(() => rmSync(scratch, { recursive: true, force: true, maxRetries: 5 }));
  const home = join(scratch, "home");
  const offline = "http://127.0.0.1:9";
  const env = { ...process.env, AAMIO_HOME: home, AAMIO_HOST: offline, AAMIO_BOARD: offline, AAMIO_VERIFYUM: offline };
  delete env.AAMIO_ADDONS;
  function run(args, code = 0, input = "") {
    const child = spawnSync(process.execPath, [bin, "--home", home, ...args],
      { input, env, cwd: scratch, encoding: "utf8", timeout: 30000, maxBuffer: 4 * 1024 * 1024 });
    assert.ifError(child.error);
    assert.equal(child.status, code, child.stderr + child.stdout);
    return child.stdout;
  }
  run(["init"]);
  // Reproduce npm's on-disk layout without downloading or running any package scripts.
  const prefix = join(home, "addon-packages", "npm");
  assert.equal(pkg.name, "aamio-" + name);
  assert.match(name, /^[a-z][a-z0-9]{0,31}$/);
  const target = join(prefix, "node_modules", pkg.name);
  mkdirSync(target, { recursive: true });
  for (const file of ["package.json", "aamio-addon.json", "process.js"]) {
    if (file !== "package.json") assert.ok(pkg.files.includes(file));
    copyFileSync(new URL(file, root), join(target, file));
  }
  writeFileSync(join(prefix, "package.json"), JSON.stringify({ private: true, dependencies: { [pkg.name]: pkg.version } }));
  return { run, addon: (args, code) => JSON.parse(run(["addon", ...args], code)) };
}

test("the CLI lists an inactive package, probes on enable, runs wave and disables it again", { skip }, (t) => {
  const { run, addon } = installed(t);
  const listed = () => addon(["list"]).addons.find((row) => row.name === name);
  const row = listed();
  assert.deepEqual([row.enabled, row.contract, row.version, row.distribution], [false, 2, pkg.version, pkg.name]);
  run(["addon", name, "wave"], 2);
  addon(["enable", name]);
  const enabled = listed();
  assert.deepEqual([enabled.enabled, enabled.commands, enabled.mcp_tools], [true, ["wave"], [tool]]);
  assert.deepEqual(addon([name, "wave"]), { hello: "world" });
  assert.deepEqual(addon([name, "wave", "--to", "Kari Ås"]), { hello: "Kari Ås" });
  assert.equal(addon([name, "wave", "--to", "æ".repeat(65)], 2).reason, "invalid_to");
  addon(["disable", name]);
  assert.equal(listed().enabled, false);
  run(["addon", name, "wave"], 2);
});

test("the MCP server lists the tool, calls it and refuses an undeclared argument", { skip }, (t) => {
  const { run, addon } = installed(t);
  addon(["enable", name]);
  const messages = [
    { id: 1, method: "initialize", params: { protocolVersion: "2025-06-18", capabilities: {} } },
    { method: "notifications/initialized" },
    { id: 2, method: "tools/list", params: {} },
    { id: 3, method: "tools/call", params: { name: tool, arguments: { to: "Ola" } } },
    { id: 4, method: "tools/call", params: { name: tool, arguments: { extra: true } } },
  ];
  const input = messages.map((m) => JSON.stringify({ jsonrpc: "2.0", ...m }) + "\n").join("");
  const replies = run(["serve"], 0, input).trim().split("\n").map((line) => JSON.parse(line));
  assert.deepEqual(replies.map((r) => r.id), [1, 2, 3, 4]);
  const [init, list, answer, error] = replies.map((r) => r.result);
  assert.ok(init.protocolVersion);
  assert.deepEqual(list.tools.find((t) => t.name === tool), manifest.tools[0]);
  assert.deepEqual(answer.structuredContent, { hello: "Ola" });
  assert.equal(error.isError, true);
  assert.deepEqual(error.structuredContent.given, ["extra"]);
});
