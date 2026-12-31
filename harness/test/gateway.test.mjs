import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { after, before, test } from "node:test";
import { openaiCost, readLedger, savedText, startGateway } from "../src/gateway.mjs";
import { agentEnv, readApiKey, readModel, withDirect, writeState } from "../src/setup.mjs";

const ID = "deepseek/deepseek-v4.1-flash-1214";
const config = {
	limits: { total_usd: 10, max_output_tokens: 1000 },
	models: { "gpt-x": { provider: "openai", context: 272000, input_price: 8, max_price_per_million: { input: 10, output: 40, cache_read: 0.4 } }, [ID]: { hosts: ["deepseek"], max_price_per_million: { input: 0.3, output: 1.2 } } },
};
let upstream, upstreamUrl, seen, mode;

before(async () => {
	upstream = createServer(async (req, res) => {
		let text = "";
		for await (const chunk of req) text += chunk;
		seen.push({ url: req.url, auth: req.headers.authorization, body: JSON.parse(text) });
		if (mode === "bad key") {
			res.writeHead(401);
			return res.end("{}");
		}
		if (mode === "error") {
			res.writeHead(402, { "content-type": "application/json" });
			return res.end(JSON.stringify({ error: { message: "key limit" } }));
		}
		res.writeHead(200, { "content-type": "text/event-stream" });
		if (req.url === "/responses") {
			const event = (data) => res.write(`event: ${data.type}\ndata: ${JSON.stringify(data)}\n\n`);
			event({ type: "response.created", response: { usage: null, error: null } });
			event({ type: "response.output_item.done", item: { type: "function_call", name: "mcp__dataset__save_answer", arguments: '{"answer":"hé"}' } });
			event({ type: "response.completed", response: { usage: { input_tokens: 1000, output_tokens: 100, input_tokens_details: { cached_tokens: 500, cache_write_tokens: 400 } } } });
			return res.end();
		}
		res.write(`data: ${JSON.stringify({ provider: "DeepSeek", choices: [{ delta: { content: "hé" } }] })}\n\n`);
		if (mode === "hang") return;
		if (mode === "save") {
			const part = (fn) => res.write(`data: ${JSON.stringify({ choices: [{ delta: { tool_calls: [{ index: 0, function: fn }] } }] })}\n\n`);
			part({ name: "mcp__dataset__save_answer", arguments: '{"prompt_id":1,"ans' });
			part({ arguments: 'wer":"  hé  "}' });
		}
		res.write(`data: ${JSON.stringify({ provider: "DeepSeek", choices: [], usage: { prompt_tokens: 10, completion_tokens: 5, cost: 0.004 } })}\n\n`);
		res.end("data: [DONE]\n\n");
	});
	await new Promise((r) => upstream.listen(0, "127.0.0.1", r));
	upstreamUrl = `http://127.0.0.1:${upstream.address().port}`;
});
after(() => {
	upstream.closeAllConnections();
	upstream.close();
});

async function setup(t, given = {}) {
	const { sessionLimit = 1, total } = given;
	seen = [];
	mode = "ok";
	const ledgerPath = join(mkdtempSync(join(tmpdir(), "gateway-")), "ledger.jsonl");
	const gateway = await startGateway({ config: { ...config, limits: { ...config.limits, total_usd: total ?? 10 } }, envKeys: { openrouter: "env" in given ? given.env : "real-key", openai: "env" in given ? given.env : "sk-openai" }, upstreams: { openrouter: upstreamUrl, openai: upstreamUrl }, ledgerPath, session: "s1", token: "local", sessionLimit });
	t.after(() => gateway.close());
	const post = (body, token = "local", signal) => fetch(`${gateway.url("openrouter")}/chat/completions`, { method: "POST", signal, headers: { authorization: `Bearer ${token}` }, body: JSON.stringify({ messages: [], stream: true, ...body }) });
	const ask = (body, key = "local", provider = "openai") => fetch(`${gateway.url(provider)}/responses`, { method: "POST", headers: { authorization: `Bearer ${key}` }, body: JSON.stringify({ input: [], stream: true, model: "gpt-x", ...body }) });
	return { gateway, ledgerPath, post, ask };
}

test("pins the host, caps output, drops routing and records cost", async (t) => {
	const { post, ledgerPath, gateway } = await setup(t);
	const res = await post({ model: ID, max_tokens: 900000, models: ["openai/gpt"], plugins: [{ id: "web" }], provider: { only: ["other"] }, reasoning: { effort: "medium" }, tools: [{ type: "function" }, { type: "openrouter:web_search" }] });
	assert.match(await res.text(), /hé/);
	const { auth, body } = seen[0];
	assert.equal(auth, "Bearer real-key");
	assert.deepEqual(body.provider, { only: ["deepseek"], order: ["deepseek"], allow_fallbacks: false });
	assert.equal(body.max_tokens, 1000);
	assert.equal(body.models, undefined);
	assert.equal(body.plugins, undefined);
	assert.equal(body.tools.length, 1);
	const [row] = readLedger(ledgerPath);
	assert.deepEqual([row.host, row.thinking, row.cost_usd, row.cost_estimated], ["DeepSeek", "medium", 0.004, false]);
	assert.equal(gateway.spent().session, 0.004);
});

test("refuses unapproved models, other providers and other local programs", async (t) => {
	const { post, gateway } = await setup(t);
	assert.equal((await post({ model: "anthropic/claude-opus-5.5" })).status, 403);
	assert.equal((await post({ model: "__proto__" })).status, 403);
	assert.equal((await fetch(gateway.url("openrouter").replace("/local/", "/wrong/") + "/chat/completions", { method: "POST", body: "{}" })).status, 401);
	assert.equal((await fetch(`${gateway.url("openrouter")}/messages`, { method: "POST", body: "{}" })).status, 404);
	assert.equal(seen.length, 0);
});

test("stops before the session and total limits, counting calls in progress", async (t) => {
	const { post } = await setup(t, { sessionLimit: 0.0025 });
	const statuses = (await Promise.all([1, 2, 3, 4].map(() => post({ model: ID })))).map((r) => r.status);
	assert.deepEqual(statuses.sort(), [200, 200, 403, 403]);
	const second = await setup(t, { total: 0.0045 });
	await (await second.post({ model: ID })).text();
	const blocked = await second.post({ model: ID });
	assert.equal(blocked.status, 403);
	assert.match(await blocked.text(), /Total spending limit/);
});

test("a stopped call counts at its worst case, a refused one costs nothing", async (t) => {
	const { post, ledgerPath } = await setup(t);
	mode = "hang";
	const abort = new AbortController();
	const res = await post({ model: ID }, "local", abort.signal);
	await res.body.getReader().read();
	abort.abort();
	while (readLedger(ledgerPath).length < 1) await new Promise((r) => setTimeout(r, 10));
	mode = "error";
	assert.equal((await post({ model: ID })).status, 402);
	while (readLedger(ledgerPath).length < 2) await new Promise((r) => setTimeout(r, 10));
	const [stopped, refused] = readLedger(ledgerPath);
	assert.ok(stopped.cost_estimated && stopped.cost_usd > 0.001);
	assert.deepEqual([refused.cost_usd, refused.status], [0, 402]);
});

test("reads the key from .env and keeps every key out of the agent's environment", () => {
	const root = mkdtempSync(join(tmpdir(), "root-"));
	writeFileSync(join(root, ".env"), 'A=1\nOPENROUTER_API_KEY="abc" # mine\n');
	assert.equal(readApiKey(root, "openrouter", {}), "abc");
	writeFileSync(join(root, ".env"), "OPENROUTER_API_KEY=   # none\n");
	assert.equal(readApiKey(root, "openrouter", {}), undefined);
	writeFileSync(join(root, ".env"), "export OPENAI_API_KEY=sk-1\nMY_OPENROUTER_API_KEY=no\n");
	assert.deepEqual([readApiKey(root, "openai", {}), readApiKey(root, "openrouter", {})], ["sk-1", undefined]);
	const env = agentEnv({ PATH: "/bin", HF_TOKEN: "x", OPENROUTER_API_KEY: "x", OPENAI_API_KEY: "x", ANTHROPIC_BASE_URL: "x" }, "/s", {});
	assert.deepEqual(Object.keys(env).sort(), ["ONECODE_AGENT_DIR", "ONECODE_CONFIG_MODE", "ONECODE_STATE_DIR", "PATH"]);
});

test("uses the key from /login first, then .env, and explains a missing or refused key", async (t) => {
	const { post } = await setup(t);
	await (await post({ model: ID }, "login-key")).text();
	await (await post({ model: ID })).text();
	assert.deepEqual(seen.map((call) => call.auth), ["Bearer login-key", "Bearer real-key"]);
	mode = "bad key";
	const refused = await post({ model: ID }, "login-key");
	assert.equal(refused.status, 401);
	assert.match(await refused.text(), /refused the key.*\/login openrouter/);
	const none = await setup(t, { env: undefined });
	assert.match(await (await none.post({ model: ID })).text(), /No OpenRouter key yet.*\/login openrouter/);
	assert.equal(seen.length, 0);
});

test("keeps the model picked with /model, and falls back to the default", () => {
	const state = mkdtempSync(join(tmpdir(), "state-"));
	mkdirSync(join(state, "agent"));
	const offered = { default_model: "a", models: { a: {}, b: {} } };
	const pick = (defaultProvider, defaultModel) => writeFileSync(join(state, "agent", "settings.json"), JSON.stringify({ defaultProvider, defaultModel, balforgeDefault: "a" }));
	assert.equal(readModel(state, offered), "a");
	pick("openrouter", "b");
	assert.equal(readModel(state, offered), "b");
	pick("openrouter", "gone");
	assert.equal(readModel(state, offered), "a");
	pick("anthropic", "b");
	assert.equal(readModel(state, offered), "a");
	pick("openrouter", "a");
	assert.equal(readModel(state, { ...offered, default_model: "b" }), "b", "a new default applies when nothing was picked");
	pick("openrouter", "b");
	writeFileSync(join(state, "model-choice"), "a");
	assert.equal(readModel(state, offered), "a", "an automatic switch to the teacher isn't a choice");
});

test("records a hash of the text a model saves, also when it arrives in pieces", async (t) => {
	const { post, ledgerPath } = await setup(t);
	mode = "save";
	await (await post({ model: ID })).text();
	const [row] = readLedger(ledgerPath);
	assert.deepEqual(row.saved, [createHash("sha256").update("hé").digest("hex")]);
	assert.equal(savedText("bash", { command: "ls" }), undefined);
});

test("calls OpenAI itself with its own key, stores nothing there and works out the cost", async (t) => {
	const { ask, ledgerPath } = await setup(t);
	const tools = [{ type: "function", name: "read" }, { type: "web_search" }];
	await (await ask({ max_output_tokens: 90000, store: true, background: true, previous_response_id: "r", service_tier: "priority", prompt_cache_retention: "24h", reasoning: { effort: "high" }, tools, input: [{ type: "additional_tools", tools }] })).text();
	const [{ url, auth, body }] = seen;
	assert.deepEqual([url, auth], ["/responses", "Bearer sk-openai"]);
	assert.deepEqual(body, { model: "gpt-x", input: [{ type: "additional_tools", tools: [tools[0]] }], stream: true, tools: [tools[0]], reasoning: { effort: "high" }, max_output_tokens: 1000, store: false, service_tier: "default" });
	const [row] = readLedger(ledgerPath);
	assert.deepEqual([row.host, row.provider, row.thinking, row.prompt_tokens, row.cost_estimated], ["OpenAI", "openai", "high", 1000, false]);
	assert.ok(Math.abs(row.cost_usd - (100 * 8 + 400 * 10 + 500 * 0.4 + 100 * 40) / 1e6) < 1e-12);
	assert.deepEqual(row.saved, [createHash("sha256").update("hé").digest("hex")]);
	const long = openaiCost({ input_tokens: 300000, output_tokens: 10 }, config.models["gpt-x"]);
	assert.ok(Math.abs(long - (300000 * 16 + 10 * 60) / 1e6) < 1e-12);
});

test("never sends one provider's key to the other", async (t) => {
	const { ask, post } = await setup(t);
	assert.equal((await ask({ model: ID })).status, 403);
	assert.equal((await post({ model: "gpt-x" })).status, 403);
	assert.equal((await ask({}, "sk-other", "other")).status, 404);
	assert.equal((await ask({}, "sk-or", "openrouter")).status, 404);
	assert.match(await (await ask({}, "chatgpt-token")).text(), /starts with sk-/);
	assert.equal(seen.length, 0);
	mode = "bad key";
	assert.match(await (await ask({})).text(), /OpenAI refused the key.*\/login openai/);
	const none = await setup(t, { env: undefined });
	assert.match(await (await none.ask({})).text(), /No OpenAI key yet.*\/login openai/);
});

test("offers a model both ways, and remembers which one was picked", () => {
	const offered = withDirect({ default_model: "a", models: { a: {}, "openai/g": { name: "G", dataset: false, hosts: ["openai"], direct: { id: "g", input_price: 1 } } } });
	assert.deepEqual(offered.models.g, { name: "G via OpenAI", dataset: false, hosts: ["openai"], provider: "openai", input_price: 1 });
	const state = mkdtempSync(join(tmpdir(), "state-"));
	mkdirSync(join(state, "agent"));
	const pick = (defaultProvider, defaultModel) => writeFileSync(join(state, "agent", "settings.json"), JSON.stringify({ defaultProvider, defaultModel, balforgeDefault: "a" }));
	pick("openai", "g");
	assert.equal(readModel(state, offered), "g");
	pick("openrouter", "g");
	assert.equal(readModel(state, offered), "a");
	pick("openrouter", "openai/g");
	assert.equal(readModel(state, offered), "openai/g");
});

test("the agents can change the project, but not keys, Git or Balforge itself", () => {
	const root = resolve(import.meta.dirname, "../..");
	const state = mkdtempSync(join(tmpdir(), "balforge-state-"));
	const rule = (path) => `Edit(/${join(root, path)}/**)`;
	writeFileSync(join(state, "settings.json"), JSON.stringify({ permissions: { deny: [rule("graph"), rule("data"), "Bash(rm:*)"] } }));
	const config = JSON.parse(readFileSync(join(root, "harness/config.json"), "utf8"));
	writeState({ root, state, config, model: config.default_model, providers: [], gatewayUrl: (id) => `http://127.0.0.1/${id}`, session: "s", python: "python" });
	const { permissions, sandbox } = JSON.parse(readFileSync(join(state, "settings.json"), "utf8"));
	assert.ok(!permissions.deny.includes(rule("graph")) && !permissions.deny.includes(rule("data")), "the old locks are gone");
	assert.ok(permissions.deny.includes("Bash(rm:*)"), "the user's own rule stays");
	for (const path of [".env", ".git", "harness/src", "harness/config.json", "harness/data"]) {
		assert.ok(permissions.deny.includes(rule(path)), path);
		assert.ok(sandbox.filesystem.denyWrite.includes(join(root, path)), path);
	}
	assert.deepEqual([permissions.defaultMode, sandbox.autoAllowBashIfSandboxed, sandbox.filesystem.allowWrite], ["default", false, [root]]);
	rmSync(state, { recursive: true });
});
