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

## D-101. A user can save their own Vizhi token (contracts 1.13.0, 2026-12-30)

**Why.** Code Factory had one Vizhi token for everybody (`CF_VIZHI_API_KEY`), so all tasks were charged to one Vizhi
project, and one user could use up the budget of all.

**Decision.** With `CF_USER_TOKENS_PUBLIC_KEY` set, the plugin page has a field "Your Vizhi token". Tasks of that user on a
Vizhi model then use it; everybody else's use the server's. Without `CF_VIZHI_API_KEY` each user needs their own, and a
task without one says so.

- **Who can read it.** The API seals the token for a public key (HPKE, RFC 9180) and cannot open it, as it cannot open the
  vault (D-51 has the same idea). The worker and the machine gateway have the other key (`CF_USER_TOKENS_KEY`). It is not
  `CF_VAULT_KEY`: the gateway must not have that one (D-44). What is sealed is bound to the user, so a row copied to another
  user does not open.
- **Where it goes.** Only into the model proxy, when a task gets its model access. A sandbox and a user's machine get the
  task's own token, as before. So it needs `CF_MODEL_PROXY=true`; the worker does not start with one and not the other.
- **Which address.** The server's `CF_VIZHI_BASE_URL`, always. A profile that names another address or another key never
  gets it.
- **Never the wrong account.** A saved token that cannot be read, or that Vizhi refuses, ends the task and says so. It does
  not go on with the server's key.
- **What is shown.** Never the token, only how it ends (`…ab12`). The settings of a user (`user_settings`), which the live
  gateway may read, do not have it: it is kept with the workspace secrets, in a workspace that no repository can have
  (`@user`). So there is no migration.
- **`SettingsField.secret` and `saved`** are additions to a text field. A Superfill that does not know them shows a plain
  text box, and saving works.
- **Recognised everywhere.** `vz_live_…` is a key by its shape (D-55, D-67): it is hidden in logs, errors and commit messages, and a
  change that has one in it is named before approval.

**Users' computers only (2027-01-01).** There the server needs no Vizhi key at all: `VIZHI_API_KEY` may stay empty, and
each user saves a token. Two things in `docker-compose.laptops.yml` kept this from working under Coolify: the worker,
which runs no task, ended on seeing the public key without the private one, and the API was told neither the Vizhi
address nor that the model proxy is on, so it never offered the field. L8 of `evals/deployments/laptops.py` covers both.

**Not done.** The token is not tried when it is saved: the API calls nobody. A wrong one shows with the first task. A new
pair of keys makes saved tokens unreadable, and users have to save them again.

**How it is checked.** `test_user_tokens.py` (store, API, worker and gateway) and `test_user_key.py` (model proxy). Once by
hand, with a real Vizhi and a scripted model behind it, and three users: one with a token, one without, one with a wrong
one. Vizhi charged each task to the right project, chose the small model for the easy task and the strong one for the hard
one, and no token was in any task, event, file or log line.
