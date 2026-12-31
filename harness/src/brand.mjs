/**
 * Shows Balforge's name and logo. Loaded before One Code, which resolves its brand once per process
 * and keeps it in this slot. Folders, settings and variables keep One Code's names. If a later
 * One Code stops reading the slot, only its own name comes back.
 */
import data from "one-code-extension/profile/brand.json" with { type: "json" };

const brand = {
	...data,
	name: "Balforge",
	bin: "./balforge",
	theme: "balforge-light/balforge",
	subtitle: "checked Ballerina training data, built on One Code",
	spinnerVerbs: ["Forging"],
	wordmark: [
		"██████╗  █████╗ ██╗     ███████╗ ██████╗ ██████╗  ██████╗ ███████╗",
		"██╔══██╗██╔══██╗██║     ██╔════╝██╔═══██╗██╔══██╗██╔════╝ ██╔════╝",
		"██████╔╝███████║██║     █████╗  ██║   ██║██████╔╝██║  ███╗█████╗  ",
		"██╔══██╗██╔══██║██║     ██╔══╝  ██║   ██║██╔══██╗██║   ██║██╔══╝  ",
		"██████╔╝██║  ██║███████╗██║     ╚██████╔╝██║  ██║╚██████╔╝███████╗",
		"╚═════╝ ╚═╝  ╚═╝╚══════╝╚═╝      ╚═════╝ ╚═╝  ╚═╝ ╚═════╝ ╚══════╝",
	],
};
globalThis[Symbol.for(`${data.idPrefix}:resolved-brand`)] = { brand, product: brand, selection: {}, profileDir: "profile" };
