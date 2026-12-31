/** Writes One Code's settings for this project into harness/.state, on every start. */
import { cpSync, existsSync, mkdirSync, readdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { PROVIDERS, providerOf } from "./gateway.mjs";

/** The agents may change the rest of the project, after asking. These stay locked: keys, Git, the Python environment, and Balforge's own program, limits and records. */
export const PROTECTED = ["harness/src", "harness/tools", "harness/agents", "harness/commands", "harness/test", "harness/node_modules", "harness/data", "harness/config.json", "harness/package.json", "harness/package-lock.json", "harness/AGENTS.md", "balforge", ".git", ".env", ".venv"];
/** Locked by earlier versions. Their rules are taken out of the saved settings. */
const UNLOCKED = ["codebase", "graph", "data", "docs", "config", "shared", "scraper", "scripts", "sft-dataset-generator"];
const SECRET = /KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL/i;
const PROVIDER_ENV = /^(ANTHROPIC|OPENAI|OPENROUTER|GEMINI|GOOGLE|AWS|AZURE|CLAUDE|ONECODE|PI)_/;

/** Balforge's green in place of One Code's orange. The code colours change so that keywords and strings stay apart. */
const THEMES = {
	balforge: { from: "onecode", vars: { clay: "#3fb27f", clayDeep: "#2c8a60" } },
	"balforge-light": { from: "onecode-light", vars: { clay: "#1f7a4d", clayDeep: "#165c39" } },
};
const THEME = "balforge-light/balforge"; // light/dark: follows the terminal

const readJson = (path) => (existsSync(path) ? JSON.parse(readFileSync(path, "utf8")) : {});
const writeJson = (path, value) => {
	writeFileSync(`${path}.tmp`, `${JSON.stringify(value, null, "\t")}\n`, { mode: 0o600 });
	renameSync(`${path}.tmp`, path);
};
const union = (...lists) => [...new Set(lists.flat().filter(Boolean))];

/** Adds the OpenAI models a second time, for people with an OpenAI key: same limits, called at OpenAI itself. */
export function withDirect(config) {
	const direct = Object.values(config.models).filter((m) => m.direct).map(({ direct: { id, input_price }, ...m }) => [id, { ...m, name: `${m.name} via OpenAI`, provider: "openai", input_price }]);
	return { ...config, models: { ...config.models, ...Object.fromEntries(direct) } };
}

/** Whether a key was saved with /login for this provider. */
export const hasLogin = (state, provider) => Boolean(readJson(join(state, "agent", "auth.json"))[provider]);

/** The model last picked with /model. Without a pick, or if it left config.json, the default, also after the default changes. */
export function readModel(state, config) {
	// Set when /build-topic or /answer-prompts switched to the teacher by itself: the model the user had before.
	const choice = join(state, "model-choice");
	const before = existsSync(choice) && readFileSync(choice, "utf8");
	if (before && Object.hasOwn(config.models, before)) return before;
	const saved = readJson(join(state, "agent", "settings.json"));
	const picked = saved.balforgeDefault && saved.defaultModel !== saved.balforgeDefault;
	return picked && Object.hasOwn(config.models, saved.defaultModel ?? "") && saved.defaultProvider === providerOf(config.models[saved.defaultModel]) ? saved.defaultModel : config.default_model;
}

/** A key set outside Balforge: the environment first, then the project's .env. Used until /login saves one. */
export function readApiKey(root, provider, env = process.env) {
	const name = PROVIDERS[provider].env;
	if (env[name]) return env[name];
	const path = join(root, ".env");
	if (!existsSync(path)) return undefined;
	const line = readFileSync(path, "utf8").split("\n").find((l) => l.split("=")[0].trim().replace(/^export\s+/, "") === name);
	const value = line?.slice(line.indexOf("=") + 1).trim() ?? "";
	const quoted = value.match(/^(["'])(.*?)\1/);
	return (quoted ? quoted[2] : value.replace(/(^|\s+)#.*$/, "")).trim() || undefined;
}

/** The environment the agent runs in: no keys, no other provider, its own state folder. */
export function agentEnv(env, state, extra) {
	const kept = Object.fromEntries(Object.entries(env).filter(([name]) => !SECRET.test(name) && !PROVIDER_ENV.test(name)));
	return { ...kept, ONECODE_STATE_DIR: state, ONECODE_AGENT_DIR: join(state, "agent"), ONECODE_CONFIG_MODE: "independent", ...extra };
}

export function writeState({ root, state, config, model, providers, gatewayUrl, session, python }) {
	const agentDir = join(state, "agent");
	mkdirSync(agentDir, { recursive: true });
	// Plan files and saved tool output also live in the state folder, so only its records and settings are locked.
	const records = ["ledger.jsonl", "settings.json", "agents", "commands", "agent/settings.json", "agent/models.json", "agent/mcp.json", "agent/auth.json"].map((path) => join(state, path));
	const locked = [...PROTECTED.map((path) => join(root, path)), ...records];
	const secret = [join(root, ".env"), join(agentDir, "auth.json")];

	const inFull = (id) => `${providerOf(config.models[id])}/${id}`;
	const models = (provider, extra = {}) => Object.entries(config.models).filter(([, m]) => providerOf(m) === provider).map(([id, m]) => ({
		id,
		name: m.dataset ? m.name : `${m.name} (chat only)`,
		reasoning: true,
		contextWindow: m.context,
		maxTokens: Math.min(m.max_output_tokens ?? Infinity, config.limits.max_output_tokens),
		cost: { input: m.max_price_per_million.input, output: m.max_price_per_million.output, cacheRead: m.max_price_per_million.cache_read, cacheWrite: 0 },
		...extra,
	}));
	writeJson(join(agentDir, "models.json"), {
		providers: {
			// Any other provider someone logs in to also leads to the gateway, which refuses it.
			...Object.fromEntries(providers.map((id) => [id, { baseUrl: gatewayUrl("other") }])),
			openrouter: {
				baseUrl: gatewayUrl("openrouter"),
				apiKey: "$DATASET_GATEWAY_TOKEN",
				api: "openai-completions",
				compat: { thinkingFormat: "openrouter", supportsDeveloperRole: false, maxTokensField: "max_tokens" },
				models: models("openrouter"),
			},
			openai: {
				baseUrl: gatewayUrl("openai"),
				apiKey: "$DATASET_GATEWAY_TOKEN",
				api: "openai-responses",
				models: models("openai", { thinkingLevelMap: { off: null, minimal: null, low: "low", medium: "medium", high: "high", xhigh: "xhigh", max: "max" } }),
			},
		},
	});
	writeJson(join(agentDir, "mcp.json"), {
		mcpServers: {
			dataset: {
				command: python,
				args: ["-u", join(root, "harness", "tools", "server.py")],
				cwd: root,
				env: { DATASET_SESSION: session, DATASET_NODE: process.execPath },
				timeout: 600, // seconds: the default of 30 is too short to download and build a project
			},
		},
	});
	const app = readJson(join(agentDir, "settings.json"));
	// pi's settings are seeded by the app itself on first run; a file with only our keys would skip that.
	const seeded = Object.keys(app).length ? app : { quietStartup: true };
	mkdirSync(join(agentDir, "themes"), { recursive: true });
	for (const [name, { from, vars }] of Object.entries(THEMES)) {
		const base = readJson(join(root, "harness", "node_modules", "one-code-extension", "profile", "themes", `${from}.json`));
		writeJson(join(agentDir, "themes", `${name}.json`), { ...base, name, vars: { ...base.vars, ...vars }, colors: { ...base.colors, syntaxKeyword: "violet", syntaxNumber: "amber", thinkingMedium: "clay", thinkingHigh: "amber" } });
	}
	// A theme picked in /settings stays.
	const theme = [undefined, "onecode-light/onecode"].includes(seeded.theme) ? THEME : seeded.theme;
	writeJson(join(agentDir, "settings.json"), { ...seeded, theme, defaultProvider: providerOf(config.models[model]), defaultModel: model, balforgeDefault: config.default_model, defaultThinkingLevel: config.thinking, enabledModels: Object.keys(config.models).map(inFull), cacheWarming: "off" });

	rmSync(join(state, "model-choice"), { force: true });

	const saved = readJson(join(state, "settings.json"));
	const tool = (name) => `mcp__dataset__${name}`;
	mkdirSync(join(root, "harness", "data", "projects"), { recursive: true });
	const noEdit = (path) => [`Edit(/${path})`, `Edit(/${path}/**)`];
	const old = new Set(UNLOCKED.flatMap((path) => noEdit(join(root, path))));
	writeJson(join(state, "settings.json"), {
		...saved,
		configMode: "independent",
		// Other helpers use the chat's model; the dataset agents name the teacher themselves (below).
		subagentModel: "inherit",
		suggestNewerModels: false,
		refreshModelCatalog: false,
		// One Code never picks a "tiny" model by itself for side jobs, so a chat-only model is used only when the user picks it.
		// The default model keeps One Code's own rating.
		modelTiers: Object.fromEntries(Object.entries(config.models).filter(([id]) => id !== config.default_model).map(([id, m]) => [inFull(id), m.dataset ? "workhorse" : "tiny"])),
		autoMode: { ...saved.autoMode, classifierModel: inFull(config.writer_model) },
		permissions: {
			...saved.permissions,
			defaultMode: "default",
			disableBypassPermissionsMode: "disable",
			additionalDirectories: [root],
			allow: union(saved.permissions?.allow, ["list_topics", "get_topic", "search_docs", "find_projects", "list_waiting", "load_prompts", "get_project", "run_code", "check_answer", "save_prompt", "save_answer", "save_review", "get_item", "status"].map(tool)),
			ask: union(saved.permissions?.ask, ["fetch_source", "export_dataset", "save_to_hf"].map(tool)),
			deny: union((saved.permissions?.deny ?? []).filter((rule) => !old.has(rule)), locked.flatMap(noEdit), secret.map((path) => `Read(/${path})`)),
		},
		sandbox: {
			enabled: true,
			failIfUnavailable: true,
			allowUnsandboxedCommands: false,
			autoAllowBashIfSandboxed: false,
			filesystem: { allowWrite: [root], denyWrite: locked, denyRead: secret },
			network: { allowedDomains: [] },
		},
	});
	for (const kind of ["agents", "commands"]) cpSync(join(root, "harness", kind), join(state, kind), { recursive: true, force: true });
	// The dataset agents always run on the teacher, whatever the chat uses.
	for (const file of readdirSync(join(root, "harness", "agents"))) {
		const text = readFileSync(join(root, "harness", "agents", file), "utf8");
		writeFileSync(join(state, "agents", file), text.replace("---\n", `---\nmodel: ${inFull(config.writer_model)}\n`));
	}
}
