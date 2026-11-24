# A chat that can change my calendar: the tool-server pattern

I wanted to type "add milk" or "move tomorrow's nap to three" into a chat on my phone and have my real shopping list and calendar change. This note covers how the pieces fit, why each one is where it is, and how I decide whether a model is allowed near the data. The service in this repo is one box in the picture; the README covers its internals.

## The shape

```
phone browser
     |
 Open WebUI  ---- OpenAI-shaped HTTP ---->  brain (a model plus its tool loop)
                                                |
                                                |  tool calls: OpenAPI or MCP
                                                v
                                            pim-tools  ---- CalDAV ---->  Radicale
                                                                             ^
 phone calendar and task apps  ---- CalDAV, direct --------------------------+
```

Four boxes, each replaceable. Open WebUI is the chat window. The brain is whatever answers an OpenAI-style completion request. pim-tools is the only thing the brain can touch. Radicale holds the data in a standard format, and the phone's own calendar and task apps read it without going through any of this.

## Decisions

**Tools, where most people would reach for retrieval.** "What's on Thursday" has one right answer and it lives in the calendar. A model reading retrieved text can paraphrase it wrong; a model calling `list_events` gets the events. Writes work the same way: one call, and the response is the stored object.

**The tool server owns correctness. The prompt does not.** A retried turn must not add a second "Milk", so adds are idempotent in the store layer and say `created: false` when the item was already there. A wrong call must not wreck a repeating series, so no code path rewrites a recurrence rule: the chat can change or cancel one day, and that is the limit. I tested the alternative. Giving a weak model a firmer system prompt ("always call a tool, complete the matching task without asking") fixed the two cases it was failing and broke two others, with real writes nobody asked for. Same score, worse outcome.

**One definition of each tool, two doors onto it.** Open WebUI and local models speak OpenAPI. Agent runtimes speak MCP. The MCP tools are generated from the OpenAPI routes, so a description I tune for one brain is the description every brain sees, and there is no second contract to drift.

**The brain sits behind an OpenAI-shaped endpoint, so swapping it is a dropdown.** The model that passes the eval today is Claude, reached through a small adapter: OpenAI chat format on one side, an agent with MCP tools on the other. The adapter is deliberately dull. It is stateless and flattens the conversation into the prompt each turn. It injects the date, weekday and timezone, because "Thursday" means nothing without them. It gives the agent the tool servers and nothing else: no built-in tools and an empty working directory, so the agent can read a calendar and cannot read a disk. It takes one request at a time. Local models stay in the same Open WebUI dropdown through the OpenAPI door, so trying one is a selection, with no rewiring.

**CalDAV is the store, so the whole stack is optional.** If the chat, the brain and this service all vanished, the phone would still show the calendar and the shopping list. That made it safe to put real data in on day one.

**Every tool call is a trace.** With an OTLP endpoint set, each call becomes a span in Tempo. The chat's latency is otherwise a single number with three suspects (front end, model, tools), and the trace says which.

## Deciding who gets to drive

The interesting failure of a chat assistant is silent: it says "added" and nothing was added, or it adds something at the wrong hour and reports success. Reading replies does not catch that. So the eval scores at the tool server. Each of 67 scripted turns runs against the real app over a recording store, seeded fresh, and the harness reads what arrived.

Two numbers gate a brain: at least 90% of cases pass, and zero writes that no case asked for. They are counted apart on purpose. A local model on a GPU passed 29 of 30 early cases, which clears 90%. Its one failure: asked to add wood screws to a list that does not exist, it got the 404 and put them on the shopping list without saying so. The pass rate would have waved that through.

| Brain | Passed | Bad writes | Median turn | Gate |
|---|---|---|---|---|
| Claude Opus 5.5, MCP door | 67 of 67 | 0 | 6.6 s | pass |
| Qwen3.6-35B-A3B Q4 on a GPU, REST door | 29 of 30 | 1 | 8.3 s | fail |
| The same model, CPU only | 26 of 30 | 0 | 37.7 s | fail |
| CPU model with a firmer prompt | 26 of 30 | 2 | 39.8 s | fail |

The local rows are from the first 30 cases; the Claude row is the current 67. Method, per-case reports and limits are in [evals/README.md](../evals/README.md). Re-testing a new local model is one command and about five minutes.

## Lessons

- **Symptom:** tool calls took about 1.1 s each in Tempo, against a server that does almost no work. **Root cause:** every CalDAV round trip re-verifies a bcrypt password hash at cost 12, roughly 250 ms, and `list_tasks` makes several round trips. **Fix:** open. Candidates are login caching in Radicale or a persistent session in the client. Without the trace I would have blamed the model.
- **Symptom:** the adapter's unit failed on its first start under systemd; the same command worked in a shell. **Root cause:** the agent's binary lives in a per-user Node directory that is on a login shell's `PATH` and not on systemd's. **Fix:** set `PATH` in the unit, with a comment saying why.
- **Symptom:** replies read "I'll check the calendar.You have one appointment tomorrow", with the agent's pre-tool sentence run straight into the answer. **Root cause:** each tool round is a new assistant message, and the adapter concatenated their text deltas with nothing between them. **Fix:** a paragraph break at every message start. It surfaced in the first scored eval runs.
- **Symptom:** none, which was the point. Adding a bearer token to a server with a live client usually means a window of failed calls. **Fix:** switch the client to send the token first, while the server still ignores it, then make the server require it.
- **Symptom:** a weak model, asked "what's on tomorrow?", made no tool call and invented three plausible events. **Root cause:** nothing in the path forces a read. **Fix:** none at the prompt level that survived testing. That model does not get to drive.

## Limits

- One user. The bearer token says "trusted caller", not who. A second person needs a brain that passes the eval on its own terms and per-user identity at the tool server.
- An eval run is one sample. Three Claude runs in an afternoon scored 29, 29 and 30 of 30 with different failures. The 90% line has room for that. The bad-write line has none.
- Local models are scored through the harness's own tool loop, which sends the same prompt and tools as production and is still a different loop from Open WebUI's.
