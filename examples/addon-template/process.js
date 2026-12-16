// Contract 2. One JSON request on stdin, one answer on stdout, then exit.
// Try it with node process.js < request.json. Keep diagnostics on stderr.
import { readFileSync } from "node:fs";

const NAME = "example";
const CONTRACT = 2;
const { version } = JSON.parse(readFileSync(new URL("./package.json", import.meta.url), "utf8"));

function answer(result, exit_code = 0) {
  return { result, exit_code, is_error: exit_code !== 0 };
}

function refused(reason, fix) {
  return answer({ status: "invalid", reason, fix }, 2);
}

function wave(to) {
  if (to == null || to === "") to = "world";
  // The schema counts Unicode code points. A JS string's length counts UTF-16 units.
  if (typeof to !== "string" || [...to].length > 64) {
    return refused("invalid_to", "to is a name of at most 64 characters.");
  }
  return answer({ hello: to });
}

function handle(request) {
  if (request?.aamio_addon !== CONTRACT) {
    return refused("not_contract_2", "This add-on speaks contract 2 of aamio's add-ons. Upgrade aamio, or install a version of this add-on made for yours.");
  }
  const { kind, name } = request;
  if (kind === "probe") {
    return answer({ ok: true, name: NAME, version, aamio_addon: CONTRACT });
  }
  if ((kind === "command" && name === "wave") || (kind === "tool" && name === "aamio_addon_" + NAME + "_wave")) {
    return wave(request.arguments?.to);
  }
  return refused("unknown_call", "Unknown command or tool. aamio addon " + NAME + " --help lists its commands.");
}

let input = "";
process.stdin.setEncoding("utf8");
for await (const chunk of process.stdin) input += chunk;
let request;
try {
  request = JSON.parse(input);
} catch {
  request = null;
}
const said = handle(request);
process.stdout.write(JSON.stringify(said));
process.exitCode = said.exit_code;
