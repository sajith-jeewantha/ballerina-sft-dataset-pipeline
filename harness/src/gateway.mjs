/**
 * The only way out to a model. One Code (main session, subagents, workflows and its own
 * side calls) talks to this local server. For every call it:
 *   - refuses a model that is not in config.json,
 *   - pins the call to the hosts approved for that model, with no fallback,
 *   - sends each provider only its own key,
 *   - refuses it when it could take the session or the total over the spending limit,
 *   - records the model, host, thinking level, tokens and cost in the ledger, and a hash of each
 *     text the model sent to a save tool, so the tools know who really wrote it.
 */
import { createHash } from "node:crypto";
import { appendFileSync, existsSync, mkdirSync, readFileSync } from "node:fs";
import { createServer } from "node:http";
import { dirname } from "node:path";

/** The two services Balforge calls. OpenAI's own API needs /responses: there its models can use tools and think. */
export const PROVIDERS = {
	openrouter: { name: "OpenRouter", url: "https://openrouter.ai/api/v1", path: "/chat/completions", env: "OPENROUTER_API_KEY" },
	openai: { name: "OpenAI", url: "https://api.openai.com/v1", path: "/responses", env: "OPENAI_API_KEY" },
};
export const providerOf = (model) => model?.provider ?? "openrouter";

/** Request fields that could route around the approved model or buy extra services. */
const DROPPED = ["models", "route", "plugins", "web_search_options", "preset", "transforms", "service_tier", "prompt_cache_retention"];
/** The only fields that reach OpenAI directly. */
const OPENAI_FIELDS = ["model", "input", "instructions", "stream", "tools", "tool_choice", "parallel_tool_calls", "reasoning", "text", "include", "temperature", "prompt_cache_key"];

export function readLedger(path) {
	if (!existsSync(path)) return [];
	return readFileSync(path, "utf8").split("\n").filter(Boolean).map((line) => JSON.parse(line));
}

/** What a save tool call contains, hashed the same way as in tools/store.py. */
export function savedText(name, args) {
	const text = {
		save_prompt: () => args.prompt,
		save_answer: () => args.answer,
		save_review: () => args.claims.map((c) => [c.claim, c.verdict, c.evidence].join("\n")).join("\n"),
	}[name?.replace(/^mcp__dataset__/, "")];
	return text && createHash("sha256").update(text().trim()).digest("hex");
}

const sum = (rows) => rows.reduce((total, row) => total + (row.cost_usd ?? 0), 0);

/** The most this call can cost: a generous token estimate of the request plus a full-length answer. */
export function worstCase(bodyText, maxTokens, price) {
	return ((Buffer.byteLength(bodyText) / 2.5) * price.input + maxTokens * price.output) / 1e6;
}

/** What a direct OpenAI call cost. OpenAI reports tokens only; above the context limit its prices rise. */
export function openaiCost(usage, model) {
	const { cached_tokens: cached = 0, cache_write_tokens: written = 0 } = usage.input_tokens_details ?? {};
	const price = model.max_price_per_million;
	const long = usage.input_tokens > model.context;
	const input = (usage.input_tokens - cached - written) * model.input_price + written * price.input + cached * price.cache_read;
	return (input * (long ? 2 : 1) + usage.output_tokens * price.output * (long ? 1.5 : 1)) / 1e6;
}

/** The same limits for OpenAI's own API. Nothing is stored there, and OpenAI's paid tools and faster tiers stay off. */
export function shapeOpenAI(body, model, limits) {
	const own = (tools) => tools.filter((tool) => tool?.type === "function");
	const out = Object.fromEntries(OPENAI_FIELDS.filter((key) => body[key] !== undefined).map((key) => [key, body[key]]));
	if (Array.isArray(out.tools)) out.tools = own(out.tools);
	if (Array.isArray(out.input)) out.input = out.input.map((item) => (Array.isArray(item?.tools) ? { ...item, tools: own(item.tools) } : item));
	const most = Math.min(model.max_output_tokens ?? Infinity, limits.max_output_tokens);
	return { ...out, max_output_tokens: Math.min(Number(body.max_output_tokens) || most, most), store: false, service_tier: "default" };
}

/** The body that goes to OpenRouter: approved hosts only, capped output, usage reported. */
export function shapeRequest(body, model, limits) {
	const out = { ...body };
	for (const key of DROPPED) delete out[key];
	if (Array.isArray(out.tools)) out.tools = out.tools.filter((tool) => tool?.type === "function");
	const most = Math.min(model.max_output_tokens ?? Infinity, limits.max_output_tokens);
	const asked = Number(body.max_completion_tokens ?? body.max_tokens) || most;
	delete out.max_completion_tokens;
	out.max_tokens = Math.min(asked, most);
	out.n = 1;
	out.provider = { only: model.hosts, order: model.hosts, allow_fallbacks: false };
	out.usage = { include: true };
	if (out.stream) out.stream_options = { include_usage: true };
	return out;
}

/** Collects host, usage and errors from a JSON body or a stream of server-sent events. */
export class ResponseReader {
	host = null;
	usage = null;
	error = null;
	#rest = "";
	#calls = [];
	#decoder = new TextDecoder();

	constructor(stream) {
		this.stream = stream;
	}
	push(chunk) {
		this.#rest += this.#decoder.decode(chunk, { stream: true });
		if (!this.stream) return;
		const lines = this.#rest.split("\n");
		this.#rest = lines.pop();
		for (const line of lines) if (line.startsWith("data:")) this.#take(line.slice(5).trim());
	}
	end() {
		if (this.stream) {
			if (this.#rest.startsWith("data:")) this.#take(this.#rest.slice(5).trim());
		} else this.#take(this.#rest);
	}
	/** Hashes of the texts this reply sends to the save tools. */
	get saved() {
		return this.#calls.flatMap(({ name, args }) => {
			try {
				return savedText(name, JSON.parse(args)) ?? [];
			} catch {
				return []; // A cut-off call: the tool never runs it either.
			}
		});
	}
	#take(text) {
		if (!text || text === "[DONE]") return;
		let data;
		try {
			data = JSON.parse(text);
		} catch {
			return;
		}
		// OpenAI's own API: whole tool calls, and the usage inside the last event.
		const reply = data.response ?? data;
		for (const item of data.item && data.type === "response.output_item.done" ? [data.item] : data.object === "response" ? data.output ?? [] : []) {
			if (item.type === "function_call") this.#calls.push({ name: item.name, args: item.arguments });
		}
		if (data.type === "error") this.error = String(data.message ?? "error").slice(0, 300);
		if (reply.error) this.error = String(reply.error.message ?? reply.error).slice(0, 300);

		if (data.provider) this.host = data.provider;
		if (reply.usage) this.usage = reply.usage;
		for (const [i, call] of (data.choices?.[0]?.delta?.tool_calls ?? data.choices?.[0]?.message?.tool_calls ?? []).entries()) {
			const kept = (this.#calls[call.index ?? i] ??= { name: "", args: "" });
			kept.name += call.function?.name ?? "";
			kept.args += call.function?.arguments ?? "";
		}
	}
}

export async function startGateway({ config, envKeys, upstreams, ledgerPath, session, token, sessionLimit }) {
	mkdirSync(dirname(ledgerPath), { recursive: true });
	const past = readLedger(ledgerPath);
	let spentTotal = sum(past);
	let spentSession = sum(past.filter((row) => row.session === session));
	let reserved = 0;

	const record = (row) => {
		spentTotal += row.cost_usd;
		spentSession += row.cost_usd;
		appendFileSync(ledgerPath, `${JSON.stringify({ at: new Date().toISOString(), session, ...row })}\n`);
	};
	const offered = (provider) => Object.keys(config.models).filter((id) => providerOf(config.models[id]) === provider);
	const fail = (res, status, message) => {
		res.writeHead(status, { "content-type": "application/json" });
		res.end(JSON.stringify({ error: { message, code: status, type: "dataset_harness" } }));
	};

	async function complete(req, res, provider, apiKey) {
		const service = PROVIDERS[provider];
		const chunks = [];
		for await (const chunk of req) chunks.push(chunk);
		let body;
		try {
			body = JSON.parse(Buffer.concat(chunks).toString("utf8"));
		} catch {
			return fail(res, 400, "The request is not valid JSON.");
		}
		const model = Object.hasOwn(config.models, body.model) ? config.models[body.model] : undefined;
		if (!model || providerOf(model) !== provider) return fail(res, 403, `Model ${body.model} is not offered through ${service.name}. Pick one with /model: ${offered(provider).join(", ")}.`);

		const direct = provider === "openai";
		const shaped = (direct ? shapeOpenAI : shapeRequest)(body, model, config.limits);
		const text = JSON.stringify(shaped);
		const hold = worstCase(text, shaped.max_output_tokens ?? shaped.max_tokens, model.max_price_per_million);
		const over = (spent, limit) => spent + reserved + hold > limit;
		if (over(spentSession, sessionLimit)) return fail(res, 403, `Spending limit reached: $${spentSession.toFixed(4)} of $${sessionLimit} used in this session. Restart with a higher --budget to continue.`);
		if (over(spentTotal, config.limits.total_usd)) return fail(res, 403, `Total spending limit reached: $${spentTotal.toFixed(4)} of $${config.limits.total_usd}. Raise total_usd in harness/config.json to continue.`);

		reserved += hold;
		const abort = new AbortController();
		res.on("close", () => abort.abort());
		const reader = new ResponseReader(Boolean(shaped.stream));
		const row = { model: body.model, thinking: body.reasoning?.effort ?? body.reasoning_effort ?? null };
		let status = 0;
		let sent = false;
		try {
			sent = true;
			const reply = await fetch(`${upstreams[provider]}${service.path}`, {
				method: "POST",
				headers: { authorization: `Bearer ${apiKey}`, "content-type": "application/json", ...(direct ? {} : { "x-title": "dataset-harness" }) },
				body: text,
				signal: abort.signal,
			});
			status = reply.status;
			if (status === 401) {
				reader.error = `${service.name} refused the key`;
				await reply.body?.cancel();
				return fail(res, 401, `${service.name} refused the key. Type /login ${provider} to enter it again.`);
			}
			res.writeHead(status, { "content-type": reply.headers.get("content-type") ?? "application/json" });
			for await (const chunk of reply.body) {
				reader.push(chunk);
				res.write(chunk);
			}
			reader.end();
			res.end();
		} catch (error) {
			reader.end();
			reader.error ??= abort.signal.aborted ? "stopped by the harness" : String(error?.message ?? error).slice(0, 300);
			if (!res.headersSent) fail(res, 502, `Could not reach the model: ${reader.error}`);
			else res.end();
		} finally {
			reserved -= hold;
			// An answered call whose cost never arrived (a stopped stream) counts at its worst case.
			const refused = !sent || status >= 400 || (status === 0 && !abort.signal.aborted);
			const usage = reader.usage;
			const cost = direct && usage ? openaiCost(usage, model) : usage?.cost;
			const known = typeof cost === "number";
			record({
				...row,
				host: direct ? "OpenAI" : reader.host,
				provider,
				status,
				prompt_tokens: usage?.prompt_tokens ?? usage?.input_tokens ?? null,
				completion_tokens: usage?.completion_tokens ?? usage?.output_tokens ?? null,
				cost_usd: known ? cost : refused ? 0 : hold,
				...(reader.saved.length ? { saved: reader.saved } : {}),
				cost_estimated: !known && !refused,
				...(reader.error ? { error: reader.error } : {}),
			});
		}
	}

	const server = createServer((req, res) => {
		// The session token and the provider are part of the address; the Authorization header carries that provider's key from /login.
		const [, given, provider, ...rest] = new URL(req.url, "http://localhost").pathname.split("/");
		if (given !== token) return fail(res, 401, "Not this harness's session.");
		if (!Object.hasOwn(PROVIDERS, provider ?? "")) return fail(res, 404, "Balforge works with OpenRouter and OpenAI only. Pick a model with /model.");
		const path = `/${rest.join("/")}`;
		if (req.method === "GET" && (path === "/v1/models" || path === "/v1/models/user")) {
			res.writeHead(200, { "content-type": "application/json" });
			return res.end(JSON.stringify({ data: offered(provider).map((id) => ({ id, object: "model" })) }));
		}
		if (req.method === "POST" && path === `/v1${PROVIDERS[provider].path}`) {
			const sent = req.headers.authorization?.replace(/^Bearer /, "");
			const apiKey = sent && sent !== token ? sent : envKeys[provider];
			if (!apiKey) return fail(res, 401, `No ${PROVIDERS[provider].name} key yet. Type /login ${provider} to add it, or pick another model with /model.`);
			if (provider === "openai" && !apiKey.startsWith("sk-")) return fail(res, 401, "Balforge needs an OpenAI API key, which starts with sk-. A ChatGPT sign-in doesn't work here. Type /login openai and enter the key.");
			return complete(req, res, provider, apiKey).catch((error) => (res.headersSent ? res.end() : fail(res, 500, String(error?.message ?? error))));
		}
		return fail(res, 404, "Balforge doesn't offer this service. Pick a model with /model.");
	});
	await new Promise((resolve, reject) => {
		server.once("error", reject);
		server.listen(0, "127.0.0.1", resolve);
	});
	return {
		url: (provider) => `http://127.0.0.1:${server.address().port}/${token}/${provider}/v1`,
		spent: () => ({ session: spentSession, total: spentTotal }),
		close: () => {
			server.closeAllConnections();
			return new Promise((resolve) => server.close(resolve));
		},
	};
}
