#!/usr/bin/env node
import { spawn } from "node:child_process";
import { randomBytes } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { PROVIDERS, readLedger, startGateway } from "./gateway.mjs";
import { agentEnv, hasLogin, readApiKey, readModel, withDirect, writeState } from "./setup.mjs";

const HELP = `Usage: ./balforge [check] [--budget <usd>] [One Code options]

  (no command)     Open Balforge. Inside, /login adds your OpenRouter or OpenAI key and /model picks a model
  check            Check the setup without calling a model
  --budget <usd>   Spending limit for this session (default: session_usd in harness/config.json)
  --help           Show this help

Useful One Code options: --continue (go on with the last session), -p "<task>" (run one task and exit).
`;
const stop = (message) => {
	process.stderr.write(`${message}\n`);
	process.exit(1);
};

const isRunning = (pid) => {
	try {
		process.kill(pid, 0); // Signal 0 only asks whether the process exists.
		return true;
	} catch (error) {
		return error.code === "EPERM";
	}
};

const harness = dirname(dirname(fileURLToPath(import.meta.url)));
const root = dirname(harness);
const state = process.env.DATASET_STATE_DIR ?? join(harness, ".state");
// The tests use their own .env folder, so they never touch the real one.
const envRoot = process.env.DATASET_ENV_DIR ?? root;
const work = process.env.DATASET_WORK_DIR ?? join(harness, "work");
const config = withDirect(JSON.parse(readFileSync(join(harness, "config.json"), "utf8")));

const args = process.argv.slice(2);
if (args.includes("--help") || args[0] === "help") {
	process.stdout.write(HELP);
	process.exit(0);
}
let budget = config.limits.session_usd;
const at = args.indexOf("--budget");
if (at >= 0) {
	budget = Number(args[at + 1]);
	if (!(budget > 0)) stop("--budget needs an amount in US dollars, such as --budget 0.50");
	args.splice(at, 2);
}
const checkOnly = args[0] === "check";
if (checkOnly && args.length > 1) stop("check takes no other options. See ./balforge --help");

const python = join(root, ".venv", "bin", "python");
const app = join(harness, "node_modules", "@one-ai", "one-code", "bin.mjs");
if (!existsSync(app)) stop("One Code is not installed. Run: npm ci --prefix harness --ignore-scripts");
if (!existsSync(python)) stop("The Python environment is missing at .venv. See the README's setup section.");
const each = (value) => Object.fromEntries(Object.keys(PROVIDERS).map((provider) => [provider, value(provider)]));
// The tests set DATASET_UPSTREAM, so that no call leaves the computer.
const upstreams = each((provider) => process.env.DATASET_UPSTREAM ?? PROVIDERS[provider].url);
const envKeys = each((provider) => readApiKey(envRoot, provider));
const loggedIn = each((provider) => hasLogin(state, provider));

const model = readModel(state, config);
const ledgerPath = join(state, "ledger.jsonl");

// Writes nothing, so it is safe while a session is open.
if (checkOnly) {
	const total = readLedger(ledgerPath).reduce((sum, row) => sum + row.cost_usd, 0);
	const keys = Object.entries(PROVIDERS).map(([id, { name }]) => `  ${name} key: ${loggedIn[id] ? "from /login" : envKeys[id] ? "from .env" : `none yet: start Balforge and type /login ${id}`}\n`).join("");
	process.stdout.write(`Balforge can start.\n${keys}  Model: ${config.models[model].name}\n  Dataset work: ${config.models[config.writer_model].name}\n  Session limit: $${budget}\n  Total spent: $${total.toFixed(4)} of $${config.limits.total_usd}\n`);
	process.exit(0);
}

// Two sessions would overwrite each other's settings and could pass the total limit together.
const running = join(state, "running");
mkdirSync(state, { recursive: true });
const other = existsSync(running) ? Number(readFileSync(running, "utf8")) : 0;
if (other && isRunning(other)) stop(`Balforge is already open in another terminal (process ${other}). Close it with /quit first.`);
writeFileSync(running, String(process.pid));
process.on("exit", () => writeFileSync(running, ""));

const temp = join(work, ".tmp");
mkdirSync(temp, { recursive: true });
const session = `${new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-")}-${randomBytes(3).toString("hex")}`;
const token = randomBytes(24).toString("hex");
const gateway = await startGateway({
	config, envKeys, upstreams, session, token, sessionLimit: budget,
	ledgerPath,
});
const { getBuiltinProviders } = await import("@earendil-works/pi-ai/providers/all");
writeState({ root, state, config, model, providers: getBuiltinProviders(), gatewayUrl: gateway.url, session, python });
const env = agentEnv(process.env, state, {
	DATASET_GATEWAY_TOKEN: token,
	DATASET_STATE_DIR: state,
	// The teacher first, then the other models that may write dataset pairs.
	DATASET_WRITERS: [...new Set([config.writer_model, ...Object.keys(config.models).filter((id) => config.models[id].dataset)])].join(","),
	...(Object.keys(PROVIDERS).some((id) => envKeys[id] || loggedIn[id]) ? {} : { DATASET_NO_KEY: "1" }),
	// `bal run <file>` compiles in Java's temporary folder; the system one is outside the sandbox.
	JAVA_OPTS: `-Djava.io.tmpdir=${temp}`,
	// Ballerina's HTTPS client unpacks a library there too, and only this variable reaches the program it runs.
	JAVA_TOOL_OPTIONS: `-Djava.io.tmpdir=${temp}`,
});

const child = spawn(process.execPath, ["--import", pathToFileURL(join(harness, "src", "brand.mjs")).href, app, "-e", join(harness, "src", "session.mjs"), ...args], { cwd: work, env, stdio: "inherit" });
for (const signal of ["SIGINT", "SIGTERM"]) process.on(signal, () => signal === "SIGTERM" && child.kill(signal));
child.on("exit", async (code, signal) => {
	const spent = gateway.spent();
	await gateway.close();
	process.stderr.write(`\nSpent this session: $${spent.session.toFixed(4)} of $${budget}. Total: $${spent.total.toFixed(4)} of $${config.limits.total_usd}.\n`);
	process.exit(code ?? (signal ? 1 : 0));
});
