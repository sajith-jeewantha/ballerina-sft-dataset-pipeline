---
description: Answer existing prompts that have no answer yet
argument-hint: <topic id> [number of prompts, or prompt ids]
---

Answer existing prompts for this request: $ARGUMENTS

The request is a topic id with an optional number of prompts (default 30), or prompt ids such as `lib.test:0044`, whose topic is the part before the colon. If it is empty, show the counts from `list_waiting` and ask me to choose.

1. Call `list_waiting` for the topic, and `status`.
2. Show me a short plan: how many prompts, which GitHub projects would be downloaded, and the money left. Wait for my yes.
3. Call `load_prompts`. Never write new prompts or change these.
4. For prompts at `needs_answer` or `needs_repair`, start `answer-writer` agents. For prompts at `needs_review`, start separate `answer-reviewer` agents.
5. Send answers that need repair to an `answer-writer`, then to a new reviewer, until each is ready, blocked or out of attempts.
6. Finish with `status`: pairs ready, prompts that failed or are blocked and why, and the cost. If pairs are ready, call `save_to_hf`. I am asked before it writes.

**Agents at once:** 6 to 12 agents of any kind together while there is work for them. Start them in one message, give each up to 10 prompts, and start the next as soon as one finishes. Use fewer only when fewer than 6 prompts need work.
