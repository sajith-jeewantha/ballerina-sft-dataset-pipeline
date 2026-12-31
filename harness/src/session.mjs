/**
 * Loaded into the chat screen. Says how to add a key, and keeps dataset work on models whose terms
 * allow training: /build-topic and /answer-prompts switch to the teacher, and other models can't start the dataset agents.
 */
import { rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";

const WRITERS = (process.env.DATASET_WRITERS ?? "").split(",");
const DATASET_AGENTS = ["prompt-writer", "answer-writer", "answer-reviewer"];

// One Code saves every switch as the new default. This file keeps the user's own choice for the next start.
const CHOICE = join(process.env.DATASET_STATE_DIR ?? ".", "model-choice");

export default function (pi) {
	let switching = false;
	const tell = (ctx, text, level) => (ctx.hasUI ? ctx.ui.notify(text, level) : process.stderr.write(`${text}\n`));

	pi.on("session_start", (_event, ctx) => {
		if (process.env.DATASET_NO_KEY && ctx.hasUI) tell(ctx, "Welcome to Balforge. Type /login openrouter to add your OpenRouter key, which the default model and dataset work need. /login openai adds an OpenAI key for GPT models. Never paste the key as a message.", "warning");
	});

	pi.on("input", async (event, ctx) => {
		if (!/^\/(build-topic|answer-prompts)(\s|$)/.test(event.text.trim())) return { action: "continue" };
		const others = ctx.sessionManager.getBranch().some((entry) => entry.type === "message" && entry.message.role === "assistant" && !WRITERS.includes(entry.message.model));
		if (others) {
			tell(ctx, "This chat has text from a model that can't be used for training data. Type /new first, then your command again.", "warning");
			return { action: "handled" };
		}
		if (!WRITERS.includes(ctx.model?.id)) {
			const chosen = ctx.model?.id;
			const teacher = ctx.modelRegistry.find("openrouter", WRITERS[0]);
			switching = true;
			const switched = teacher && (await pi.setModel(teacher));
			switching = false;
			if (!switched) {
				tell(ctx, "Could not switch to the teacher model. Pick it with /model, then try again.", "error");
				return { action: "handled" };
			}
			if (chosen) writeFileSync(CHOICE, chosen);
			tell(ctx, `Switched this chat to ${teacher.name} for dataset work.`, "info");
		}
		return { action: "continue" };
	});

	pi.on("model_select", () => {
		if (!switching) rmSync(CHOICE, { force: true }); // The user picked a model, so that is the choice now.
	});

	pi.on("tool_call", (event, ctx) => {
		const agent = String(event.input?.subagent_type ?? "").toLowerCase();
		if (event.toolName === "Agent" && DATASET_AGENTS.includes(agent) && !WRITERS.includes(ctx.model?.id)) {
			return { block: true, reason: "This model's terms don't allow building training data. Ask the user to type /new and then /build-topic or /answer-prompts, which use the teacher model." };
		}
	});
}
