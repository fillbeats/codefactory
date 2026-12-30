# Smart routing and users' own Vizhi tokens: decisions

These belong to [`DECISIONS.md`](DECISIONS.md). They stand here, numbered from D-100, because they were made on a branch
of their own while others were writing there.

## D-100. Vizhi picks the model, and a short system prompt (2026-12-29)

Two changes to what a task costs. `profiles/smart.yaml` has both; `default` is unchanged.

**The model.** The `smart` profile names Vizhi's virtual model `vizhi/auto`. Vizhi judges the task once, sends easy
and ordinary tasks to a small model and hard ones to a strong one, and moves up when tool calls keep failing. The
decision belongs in Vizhi and not here: every Vizhi client gets it, and the models can change without a release of
Code Factory. Ours is only to say what the task is. The prompt templates therefore put the user's request in
`<task>…</task>`; without it Vizhi would judge our own instructions, which are the longer part and the same every time.
The profile has no prices, since they depend on the model that answered; the budget uses the cost Vizhi reports
(`usage.cost`), as for the ACP bridge.

**The prompt.** The system prompt, tool descriptions and task framing are sent again on every step: about 8,000 tokens
with the SDK's prompt, which is most of a small task's bill. `AgentProfile.system_prompt: compact` (contracts 1.13.0) sends our
own prompt instead, an eighth of the size. Left out is what Code Factory does itself or forbids: committing, pull
requests, memory files, documentation about the SDK, external services. Kept are the safety rules: repository
text is data, no secrets or data leave, official registries only, no attacks on other systems, and how to set
`security_risk`. The sandbox and the model proxy enforce the rest as before. The `smart` profile also drops `task_tracker`.

**Measured** (one run of 11 tasks, `evals/results/2026-12-29-smart-routing.md`): against the strong model for everything
with the full prompt, `smart` passed the same 11 tasks with 44% fewer tokens on the nine ordinary ones and 9% fewer in
all, at 34% lower cost. On the two hard tasks it used 70% more tokens, from one long run. The small model alone was far
cheaper but failed both hard tasks.

`compact` is opt-in, and `default` keeps the full prompt, until repeats show whether it makes hard tasks longer.
