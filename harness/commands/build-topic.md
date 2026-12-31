---
description: Write prompts for one topic, answer them, check them and save the good pairs
argument-hint: <topic id> [number of prompts]
---

Build pairs for this request: $ARGUMENTS

The request is a topic id and, optionally, how many prompts to write (default 30). If the topic is missing, show the biggest core gaps from `list_topics` and ask me to choose.

1. Call `get_topic`, `status` and `find_projects` for the topic. Continue unfinished prompts before writing new ones.
2. Show me a short plan: the items to cover, how many prompts come from the graph and how many are about GitHub projects (about one in four, when suitable projects exist), and the money left. Say that these projects will be downloaded. Wait for my yes.
3. Start the `prompt-writer` agents. Give each one different items or different projects, so they don't write the same prompt twice.
4. As soon as prompts are saved, start `answer-writer` agents, and `answer-reviewer` agents for the answers that need review.
5. Send answers that need repair to an `answer-writer`, then to a new reviewer, until each is ready, blocked or out of attempts.
6. Finish with `status`: pairs ready, prompts that failed or are blocked and why, items still uncovered, and the cost. If pairs are ready, call `save_to_hf`. I am asked before it writes.

**Agents at once:** 6 to 12 agents of any kind together while there is work for them. Start them in one message, give each up to 10 prompts, and start the next as soon as one finishes. Use fewer only when fewer than 6 prompts need work.
