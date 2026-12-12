#!/usr/bin/env node
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SOURCE_INDEX = path.resolve(__dirname, "..", "index.js");

function usage() {
  return [
    "tz-pi-install — Install the @thinkzero/pi extension for Pi",
    "",
    "Usage:",
    "  npx @thinkzero/pi [--fleet <name>] [--mode exclusive] [--dir <pi-agent-dir>] [--dry-run]",
    "  tz-pi-install --dir ~/.pi/agent",
    "",
    "Options:",
    "  --fleet, -f <name>   Fleet name to bind (default: TZ_FLEET, else this repo's fleet)",
    "  --mode <mode>        advisory or exclusive. exclusive makes this Pi's claims block other agents",
    "                       (default: the fleet's policy, else advisory)",
    "  --dir <path>         Pi agent directory (default: PI_CODING_AGENT_DIR, PI_AGENT_DIR or ~/.pi/agent)",
    "  --dry-run            Print target path and exit without writing files",
    "  --print              Print generated extension source to stdout",
    "  --help, -h           Show this help text",
  ].join("\n");
}

function parseArgs(argv) {
  const out = {
    fleet: process.env.TZ_FLEET || "",
    mode: "",
    dir: process.env.PI_CODING_AGENT_DIR || process.env.PI_AGENT_DIR || path.join(os.homedir(), ".pi", "agent"),
    dryRun: false,
    print: false,
    help: false,
  };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--help" || arg === "-h") {
      out.help = true;
    } else if (arg === "--dry-run") {
      out.dryRun = true;
    } else if (arg === "--print") {
      out.print = true;
    } else if ((arg === "--fleet" || arg === "-f") && i + 1 < argv.length) {
      out.fleet = argv[++i];
    } else if (arg === "--mode" && i + 1 < argv.length) {
      out.mode = argv[++i];
      if (!["advisory", "exclusive"].includes(out.mode)) throw new Error(`--mode wants advisory or exclusive, got ${out.mode}`);
    } else if (arg === "--dir" && i + 1 < argv.length) {
      out.dir = argv[++i];
    } else {
      throw new Error(`unknown argument: ${arg}`);
    }
  }
  return out;
}

function buildStandaloneExtension(fleet, mode) {
  const raw = fs.readFileSync(SOURCE_INDEX, "utf8");
  const renamed = raw.replace(
    "export default function thinkzeroExtension(pi, opts = {}) {",
    "export function thinkzeroExtension(pi, opts = {}) {",
  );
  return `${renamed}\nexport default function (pi, opts = {}) {\n  return thinkzeroExtension(pi, { ${fleet ? `fleet: ${JSON.stringify(fleet)}, ` : ""}${mode ? `claimMode: ${JSON.stringify(mode)}, ` : ""}...opts });\n}\n`;
}

function main() {
  let opts;
  try {
    opts = parseArgs(process.argv.slice(2));
  } catch (err) {
    process.stderr.write(`tz-pi-install: ${err.message}\n`);
    process.exit(2);
  }
  if (opts.help) {
    process.stdout.write(`${usage()}\n`);
    return;
  }

  const extDir = path.join(path.resolve(opts.dir), "extensions");
  const target = path.join(extDir, "tz.js");
  const body = buildStandaloneExtension(opts.fleet, opts.mode);

  if (opts.print) {
    process.stdout.write(body);
    return;
  }
  if (opts.dryRun) {
    process.stdout.write(`Would install Thinkzero Pi extension -> ${target} (fleet=${opts.fleet || "this repo's"})\n`);
    return;
  }

  fs.mkdirSync(extDir, { recursive: true, mode: 0o700 });
  fs.writeFileSync(target, body, { encoding: "utf8", mode: 0o644 });
  process.stdout.write(
    [
      `Installed Thinkzero Pi extension -> ${target} (fleet=${opts.fleet || "this repo's"})`,
      "Start Pi in your repo and type /tz to check the CLI and edit settings.",
      "Pi 1.9 loads this file automatically when using this agent directory.",
      "Use one installation per agent directory. Do not also load the npm package.",
    ].join("\n") + "\n",
  );
}

main();
