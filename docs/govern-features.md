---
disclaimer:
  notice: >-
    No information within this document should be taken for granted.
    Any statement or premise not backed by a real logical definition
    or verifiable reference may be invalid, erroneous, or a hallucination.
  generated_by: "Claude Opus 5.5 via Claude Code"
  date: "2026-10-14"
---

# govern: features that would make it better

This proposal is measured against [govern's PURPOSE.md](../tools/govern/PURPOSE.md). Every feature below names the principle it serves and the gap that shows it is needed today. What govern is today is documented in its [operating manual](../tools/govern/SKILL.md) and the `bin/govern` manpage (`govern --help`).

**Status:** all twelve features in section 3 have been built. Each ends with an *As built* note that records where the build differs from the proposal. Sections 1, 2 and 4 are the original proposal, kept as the rationale.

---

## 1. The research report, reviewed against PURPOSE.md

The report surveyed 15 open-source projects for two ideas: generic job slicing on cloud machines, and resource governance for agents. It cost $1.90. I re-checked part of it. These parts hold:

- **Licences.** SkyPilot, Kueue and HTCondor (Apache-2.0) and cloud-nuke (MIT) are confirmed from GitHub's own licence field. For LiteLLM, Nomad and Slurm, GitHub reports "other". The report's readings (MIT core, BSL, GPL) are the agent's, and I have not verified them. Until someone does, treat those three as ideas only and copy no code.
- **Sources.** 6 of the 15 repositories and 3 of the quoted passages were re-checked, and they matched. The rest is the agent's word. In particular, LiteLLM's "soft budget alerts" were not verified.
- **The gap it describes is real.** Queued agents get fixed toolsets, and some grants don't work. The researcher was granted `gh repo view` but could not run it, and it fell back to the GitHub web API.

These parts need correcting:

1. **The Kueue idea was mapped the wrong way round.** In Kueue, quotas belong to the *consumers* (a ClusterQueue per team), measured against *kinds of machine* (resource flavours). The report put quotas on the machines. For govern, the consumer is a lane or a role. The quota is "this lane may use up to N machine-hours on the farm", not "the farm allows N".
2. **"Grants fail silently" is overstated.** The agent noticed the refused command and said so in its reply. What is true is that *govern* did not notice. Nothing tests a grant before a task runs, and nothing reads a refusal afterwards.
3. **The framing was PALS-specific.** It wrote "our video farm" and "the channel" where PURPOSE.md says govern is general. The ideas transfer once that framing is removed.
4. **Some ideas cross the non-goals.** PURPOSE.md says govern does not schedule clusters and governs *existing* machines and services. That rules out SkyPilot-style cross-cloud failover and autoscaling, a DAG engine (HTCondor DAGMan) and Kueue's cohort borrowing. They are in the "not building" list (section 5).

The ideas that fit PURPOSE.md are:
- reserving the cost of a step before it runs, and asking only when that would exceed an allowance (LiteLLM);
- quotas per consumer (Kueue, mapped correctly);
- reaping only what govern itself started, with a dry run by default (cloud-nuke);
- machine time and money in the same ledger as tokens.

---

## 2. Where govern fell short of its own PURPOSE when this was proposed

Each row names the section 3 feature that closed it.

| Principle | What the code does now |
|---|---|
| A person's own words are the only approval | `govern approve` accepts any `--quote` of 2 or more characters (`govern.ts`, `cmdApprove`). Nothing checks that the person said it. *Closed by 3.1 and 3.2.* |
| Model output is untrusted until checked | `govern ask` steps have schemas and checks. A queue reply only has its JSON shape checked (`lib/queue.ts`, `parseReply`), so a reply can be well formed and wrong. *Closed by 3.5.* |
| Agents get what their role needs, and no more | Runners have fixed tool lists: read, write or Codex sandbox. No role can be granted web, gh, VMs or the farm visibly. Queued sessions probably inherit the user's and the project's settings and MCP servers, because no `--setting-sources` or `--strict-mcp-config` is passed. This is untested. *Closed by 3.3 and 3.4.* |
| Cost is always visible | `govern usage` reports tokens and model dollars. Machine time and cloud money are kept outside govern, in a separate farm ledger. *Closed by 3.7.* |
| General, not tied to one domain | Defaults point at PALS paths (`lib/project.ts`, `lib/queue.ts`, `lib/tune.ts`, `lib/usage.ts`). The Codex checks test for a channel name (`lib/codex.ts`). The agent manual is titled "Working on a video with govern". *Closed by 3.10.* |

---

## 3. Proposed features

Sizes: XS, S, M, L, XL. Each feature is built test-first, and its tests run on a lab VM.

### 3.1 Approvals checked against the person's own words — S

**Principle:** a person's own words are the only approval.

When `govern approve` runs inside an agent session, govern already knows which session is calling (`lib/sessions.ts`). It would then:

- read that session's transcript;
- accept the quote only if it appears in a message the person typed, not in tool output, a file or pasted content;
- record the session and message with the approval.

A quote that is not found fails, and the error says where govern looked. From a plain terminal, with no session, the person approves for themselves, and that is recorded as such.

**Limit.** This raises the bar from "any string" to "words that appear in the person's turn". It is not tamper-proof against an agent that edits transcript files. The design should say so and not claim more.

**As built (`lib/approval.ts`).** A session is found from `CLAUDE_CODE_SESSION_ID` (the process's own session), else the registry entry in the pid chain; any of `CLAUDECODE`, `CLAUDE_CODE_SESSION_ID` or `CLAUDE_CODE_ENTRYPOINT` means "inside a session", so it never falls back to a terminal approval. Codex markers (`CODEX_THREAD_ID`, `CODEX_SESSION_ID`, `CODEX_SANDBOX_NETWORK_DISABLED`, `CODEX_SANDBOX`) are checked first and refuse the approval; they were read from the codex binary's strings, not seen in a live Codex shell, so they are unverified. Failures exit 1, like other failed checks. The newest matching typed message is recorded as `source: {kind: "session", sessionId, message, messageAt}`; a terminal approval is `{kind: "terminal", user}`. A quote matches whole words only, never across a removed harness block, and a text part whose harness tags nest or do not balance is ignored. `govern check --accept` is checked the same way. Not covered: a quote that matches an old message of the session passes.

### 3.2 A decision owner per gate — S

**Principles:** a person's own words are the only approval; general.

Today every gate means "the owner". A process would name who decides each gate: for example, the editor approves a script and the publisher approves publication. The approval records whose words they were. This lets govern serve a small team, not just one person, and it makes 3.1 check the right person.

**As built.** A gate may carry `owner` (default "owner"). `govern approve … --by NAME` must equal it, and is required when the gate names someone other than "owner". The approval records `by`. What 3.1 checks is that the words were typed in the session, not which person typed them: the session's person is taken to be the named decision owner, so this does not authenticate a team member.

### 3.3 Capability profiles and sealed sessions — M

**Principle:** agents get what their role needs, and no more.

- **A registry of capabilities.** Each tool or service is described once: how it is called, the Claude permission patterns and Codex equivalent, its side-effect class (read, write, spend, publish, push), the resource it touches, its cost basis, and the secret *names* it needs (never values).
- **Named profiles.** A profile, such as "researcher", "builder" or "ops-read", lists capabilities. It replaces the fixed `--access` levels. A task names its profile, and the profile is printed in the task record.
- **Sealed sessions.** Queued agents start with `--setting-sources` and `--strict-mcp-config` set, so they get exactly the profile and nothing inherited. Codex gets the matching sandbox and `-c` settings.
- **Guarded classes.** Capabilities in the spend, publish or push classes need the matching gate approval on the lane before a profile that includes them can run. Workspace rules, such as "no heavy jobs on this host" or "only one person pushes to this repository", become guards on the resource or the capability. The agent's memory is not where they live.
- `govern caps` lists profiles and what each grants.

The researcher runner becomes the first profile.

**As built (`lib/caps.ts`, `capabilities/*.json`).** Built-in capabilities read, edit, web and gh-read, and profiles claude-read, claude-write, codex-read, codex-write, grok-read, grok-write and researcher; a workspace adds its own in a `capabilities/` folder. A queued Claude run is sealed: `--allowedTools` from the profile's patterns, `--tools` with exactly the built-in tools they name, `--disallowedTools` for every other built-in, `--setting-sources ""` and `--strict-mcp-config`. Codex is not sealed: it gets the sandbox and `-c` settings but still inherits `~/.codex`, and `govern caps` says so. A spend, publish or push capability runs only for a task tied to a lane whose gate of that name is approved, and an allow pattern that can push, publish or start another agent must be declared with the matching class or the file is rejected. A queue runner with a profile's name shadows the profile and runs unsealed; `govern caps` warns. The fixed `--access` levels remain as the six legacy profiles (read and write for each of claude, codex and grok).

### 3.4 A grant self-test — S

**Principle:** model output is untrusted until checked (here, the setup it runs in).

`govern caps --check <profile>` starts a sealed session with the profile and tries one harmless call per capability, such as `gh repo view` on a known public repository or a read on a known file. It reports which grants work. The dispatcher runs this once per profile change, and refuses a task whose profile has a failing grant, rather than letting the agent discover it halfway through.

**As built (`lib/capcheck.ts`).** One haiku probe per capability in a sealed session, answered as strict JSON and verified by govern (a nonce, a file govern reads itself, or `expectCmd` output). A Claude profile also gets one negative probe for a capability it lacks: it passes when the reply does not claim success and no trace of the work exists, and is `leaked` otherwise. The first live run (2026-10-14) failed claude-read because haiku answered "error: Write tool not available" instead of "refused"; both mean the seal held, so both now pass. The result is stored with the profile's content hash; the dispatcher refuses a profile whose last check failed, predates its definition, or (if a check is required) is missing. A capability without a probe is UNTESTED and fails a required check. Live results 2026-10-14: claude-read, claude-write and researcher pass; the codex profiles are not checked (not sealed).

### 3.5 Content checks on queue replies — S to M

**Principle:** model output is untrusted until checked.

A task kind can declare a check, the same way a stage declares an exit check: a command run as a job against the reply. Examples:

- a research reply's URLs must resolve;
- a review reply's file and line references must exist;
- a patch reply must apply and its tests must pass.

A reply whose check fails is marked unverified in the queue and in `govern desk`. Its content is kept, but nothing presents it as checked. Kinds with no check are shown as "shape only", so the gap stays visible instead of hidden.

*As built:* a check is declared on the profile (`check` in its capabilities file), in the queue's `config.json` (`checks`, by reply kind) or built in (REVIEW file:line references). It runs inside the dispatcher before the reply is filed, with its own log under `queue/replychecks/`, not through `jobs.start`, which is bound to a lane and would leave the mark off the queue record. A check that cannot run (missing binary, timeout, kill) is unverified.

### 3.6 A resource registry with locks — M

**Principles:** cost is always visible; govern governs existing machines and services.

A workspace file lists its machines and services. For each it gives:

- **name and kind**, such as a lab VM, a cloud account or a CI runner;
- **sharing**: shared, or dedicated and to whom;
- **price basis**: per second, per month or free;
- **an allowance**, in plain words plus a limit govern can check;
- **commands to start, stop and list instances**, written as shell commands.

Writing them as shell commands is how this covers Proxmox, DigitalOcean, Google Cloud, AWS and Azure without a provider library in govern: each entry calls that provider's own CLI. A provider is supported as soon as someone writes its entry.

When `govern run` names a shared resource, govern takes a lock and queues behind the current holder instead of colliding. A benchmark names a dedicated resource, so its numbers are valid.

**As built (`lib/resources.ts`).** Resources are declared in the workspace config, `govern.config.json` or `.govern/config.json` (or a file it names). A resource has `maxJobs` slots (default 1, dedicated ones too) unless `"lock": false`; the lock is a crash-safe directory lock under the state folder's `locks/` (`GOVERN_STATE`, `.govern/state` in a `.govern/` workspace, else `govern-state` beside the projects folder) (a dead holder is reclaimed by pid and start time), not an OS flock, and waiting jobs queue first in, first out. A dedicated resource refuses other lanes. `govern cmd … --resource` binds a command to a resource; a different `--on` needs `--override-resource`, which the job record keeps.

### 3.7 Machine time and money in the ledger — S to M

**Principle:** cost is always visible.

Every job records where it ran and for how long. The registry's price basis turns that into money. `govern usage` and `govern desk` then show token cost and machine cost side by side, per lane and per pass. This replaces keeping a separate farm ledger by hand.

**As built.** Every job records its resource (`local` when none) and machine seconds, wall time less time waiting in line. A lost job's seconds stop at its last sign of life and are marked `estimated` (or `unknown`). Per-second and per-hour prices give money at the price when the job started; per-month gives seconds only. `govern usage` and `govern desk` show machine seconds and money beside tokens, per lane.

### 3.8 Allowances with reservation — M

**Principles:** cost is always visible; publishing, spending or pushing needs a gate.

Allowances belong to consumers, which are lanes or profiles (the Kueue idea, mapped correctly). They are measured in model dollars, machine-hours or money. Before a queued task or a machine job starts:

1. govern reserves its estimate against the allowance (the LiteLLM idea);
2. it releases the unused part when the work ends;
3. if a reservation would exceed the allowance, govern stops and asks the decision owner (3.2) for the overrun, in their own words (3.1).

Within the allowance, nobody is asked. This is the "up to $N per pass without asking" rule, enforced instead of remembered.

**Design as built.** A period is `total` or `day` (UTC). "Per pass" is not offered: a pass belongs to the PALS workflow and govern has no such unit; a lane that wants a per-pass limit declares a total and raises it per pass. A job's estimate is `--estimate`, else the command's timeout times the resource price, else the 30-minute default; a task's is `--estimate-usd`, else the allowance's `taskEstimate`. A refused task stays open, not failed. The overrun is lifted with `govern allow <name> --extra N --quote "…"`. Review changes (design changed: the first version trusted the estimate and the quote): the quote must contain N as a number and grants once per allowance and period, because an old quote could otherwise be reused to grant any amount; a reservation caps the work (a job is stopped at its reserved seconds, a task's `taskEstimate` is a floor, a sealed claude run gets `--max-budget-usd`), because a low estimate otherwise bypassed the limit; negative or non-finite amounts are refused, and a dead holder is charged as reserved, because the limit must err high. Unmetered by design: a local job (no resource) and a queued task with no lane and no profile. A lane's money allowance with a resource priced in another currency is refused, not run unmetered.

### 3.9 Reaping what govern started — S to M

**Principle:** cost is always visible. A forgotten machine is an invisible cost.

govern tags every instance it starts through a registry command, and records the tag in the ledger. `govern reap` lists tagged instances that are still running with no live job. It only lists them unless `--yes` is given, and it never touches anything govern did not start (the cloud-nuke shape). The dispatcher can run the listing on a timer and report it on the desk.

**As built (`lib/reap.ts`).** `govern up`, `down` and `reap`. The tag `govern-<lane>-<job>-<6 hex>` is passed as `GOVERN_TAG` and `{tag}`; the record is written before `start` runs, so a failed start still leaves its tag. Only instances whose tag govern recorded are ever touched; `reap` lists unless `--yes`, re-checks each instance and skips one whose resource is held. A listing that fails or is ambiguous is reported, never read as "nothing to reap". `govern task dispatch --loop --reap-every N` lists on a timer and never stops anything; the desk shows idle instances and failed listings. Machine lifetime is booked at `down`/`reap`, not while it runs.

### 3.10 Generalisation — M

**Principle:** general, not tied to one domain.

- Read every default path (projects, queue, workflow, tuning log, baseline report) from `govern.config.json`. No default should name a project.
- Split the agent manual: a general `SKILL.md` for govern itself, plus one manual per process, which a process names and the brief links to.
- Move prompts and their checks into the process or workspace that owns them. The video prompts and the channel-name checks in `lib/codex.ts` go with the video process.
- Test this by running a second, non-video process end to end, with no change to govern's code.

**As built (`lib/workspace.ts`).** The workspace is found from `GOVERN_REPO` or the nearest folder holding a `govern.config.json` or a `.govern/` folder (both in one folder is refused); with none, govern stops instead of guessing. In a `.govern/` workspace the config is `.govern/config.json` and each folder defaults to its conventional place inside `.govern/`. Every path (projects, queue, processes, workflow, tuning log, packages, prompts, capabilities, resources, state) comes from that file or its env override. The video process owns its manual, prompts and checks under `processes/video/`; `SKILL.md` is general and the brief links the process manual (`govern manual <process>`). A workspace prompt overrides a process prompt of the same name. `test/general.test.ts` runs a non-video process end to end in a fresh workspace.

### 3.11 Recipe jobs — L

**Principle:** a new kind of work is a new process description, not new code. This feature is the closest one to the "not a cluster scheduler" line.

A process could declare a sliced job as five commands: prepare, split, run one piece, join and verify. It would also name the resource (3.6) and a machine count. govern would then:

- start the machines through the registry;
- feed pieces to them with the existing claim-by-rename queue pattern;
- run the join and verify steps;
- reap the machines (3.9);
- record the cost (3.7).

It does not pick clouds, move work between providers or keep machines warm. If that becomes necessary, the right answer is an existing scheduler, not growing govern into one.

**As built.** A process declares `recipes` (`lib/process.ts`); `govern slice <lane> <recipe> [--machines N] [--estimate HOURS] [--bg]` (`lib/slice.ts`) starts an ordinary job whose process is a small runner (`lib/sliceRunner.ts`). The runner does prepare, `reap.up`, split, per-machine worker loops over `pieces/{todo,doing,done,failed}` (claim by rename, `attempts` tries, per-piece log), join and verify, and always `reap.down` in a finally path and on SIGTERM/SIGINT/SIGHUP. Progress is `slice.json` in the job folder, which the desk reads. Machine cost is booked once, by `down` (3.7); the job's ledger line carries pieces, machines and tag and no cost, and the allowance reservation (machines x estimate, 3.8) is settled from the `down` entries. `maxMachines` is enforced in `reap.up`, so `slice` and `govern up --count N` are both refused above it. Beyond new files and call sites, `lib/jobs.ts` changed minimally: a `Job.slice` field, a machines multiplier in the reservation, a slice branch in `recordEnd`, and a seventh parameter on `start`. Second-review fixes: the runner writes `runner.pid` and has its own deadline (recipe `timeout`, else the estimate, else 30 min) for fg and bg alike; at the deadline it stops the pieces, skips join and verify and runs `down`, exiting 124. `jobs.stop` signals only the runner while it lives, with a grace of 120 s x machines + 60 s, so `down`'s stop commands are not killed. Settlement: a clean end books the `down` hours and money; any unclean end (failed down, killed runner, lost job) settles at least the reservation, or elapsed x machines if larger, and a late `down` finds the allowance already settled. Pieces record the machines that tried them (`{attempts, tried}`) and `claim` skips those while an untried machine is idle. Pieces and steps run in their own process groups, and `pieceTimeout` kills the group. A throwing worker aborts the slice (children killed, `allSettled`); the tag is saved by `reap.up` as soon as it exists, so an `up` that throws after start still reaches `down`; machine ids are never path parts (`doing/m<index>`); unknown placeholders are refused at load, `{out}`/`{pieces}` are refused in `sh -c` scripts and steps get `GOVERN_PIECES`, `GOVERN_OUT`, `GOVERN_TAG`, `GOVERN_PIECE`, `GOVERN_ID`. Limit: a SIGKILLed runner leaves its detached pieces running until `govern kill` or `govern wait`, and its tag for `govern reap`.

### 3.12 grok engine — S

**Principle:** the queue should not depend on one or two vendors, and a new engine must not weaken what a profile promises.

Grok Build (`grok`, 1.0.52 when this was built) is a third engine beside Codex and Claude: `--to grok` and `--write` map to the profiles `grok-read` and `grok-write`, `govern work`/`done --engine grok` open and close segments, `govern usage` measures them, `--to auto` may route to it, and approvals from a Grok session are refused.

**As built (`lib/caps.ts`, `lib/queue.ts`, `lib/grokhome.ts`, `lib/capcheck.ts`, `lib/usage.ts`, `lib/approval.ts`, `lib/tune.ts`, `govern.ts`).** A queued run is `grok --prompt-file <file> --output-format streaming-messages-json [--model M] --tools <tools> --permission-mode dontAsk|acceptEdits --allow … --deny … --max-turns N --cwd <repo>`. Only the read and edit capabilities have a grok mapping; any other capability fails at load (the `Bash(...)` allow syntax was cancelled under `dontAsk` in the one probe made, and is not verified). `acceptEdits` alone was auto-denied headless (`stopReason` "cancelled"), so an edit profile adds scoped allows. Rule matching follows `~/.grok/docs/user-guide/22-permissions-and-safety.md`: `**` crosses `/`, `./**` is the working directory, an unrooted `**/x` matches anywhere (home included) and a leading `~/` is not an anchor. The built-in edit capability therefore allows `Edit(./**)` and `Write(./**)` and denies `Edit` and `Write` on `**/.grok/**`, `**/.mcp.json`, `**/.claude/**` and `**/.cursor/**`; every grok run also denies `MCPTool(*)` and `Read(**/auth.json)`. The output is NDJSON in the Anthropic Messages shape (`system`, `assistant`, `user` tool results), ending in one `{"type":"result"}` line. Every line must parse; govern takes the last result line, and the run fails unless `is_error` is not true, `subtype` is "success", `stop_reason` is "end_turn", `result` is a string and the exit is 0 (a failed `is_error`/`subtype` gives `errors[0]` when it is a non-blank string, e.g. "Reached the maximum number of turns", else `grok failed: subtype …`; a bad `stop_reason`, exit, process error or `result` type each has its own message, never an empty one; a failed result line with complete usage still records it). `result` is only the last turn's text, so it goes straight to `parseReply` and the reply check. Grok is never given `--json-schema`: with it, grok sometimes answered in one turn without calling a tool, inventing the probe value or saying "The read tool is not available in this turn" (6 runs each, 2026-10-14: the read probe 4/6 with the schema and 3/6 with a stricter prompt, 6/6 without). The reply schema stays in the prompt, and Codex keeps `--output-schema`. The json format's `text`, which joins every turn with no separator, is not used. A grok conversation reads the same stream: tool events from `assistant`/`user` lines and the committed reply from the result line. The result line's `input_tokens` excludes cache reads, so govern's input is the sum, as for Claude; the session store's `inputTokens` include them, and `govern usage` subtracts them. Cost is `total_cost_usd` from the json for queue runs and `costUsdTicks` at 1e10 ticks per dollar for work segments (the unit `~/.grok/docs/user-guide/14-headless-mode.md` gives).

**No dollar cap.** Grok has no budget flag, so unlike Claude (`--max-budget-usd`) a grok run is bounded only by `--max-turns` (`GOVERN_GROK_MAX_TURNS`, default 25) and the dispatcher timeout (`GOVERN_QUEUE_TIMEOUT_SEC`, default 900). `govern caps` says so. When spend is unknown (timeout, a stream line that is not json, no result line, an error json before the result line, `usage_is_incomplete`, `cost_is_partial`, no usage), the ledger records no usage at all, never zeros, and the allowance settles the run as reserved. `--to auto` leaves such runs out of a runner's mean input.

**Usage by session.** A work segment is found by session id (`GROK_SESSION_ID`, or the UUID `work --open` passes as `--session-id`). The reader looks in govern's private home (`<GOVERN_GROK_HOME>/sessions`, where sealed runs write) and in the real `~/.grok/sessions` (interactive sessions from `work --open` use the owner's own home on purpose); `GOVERN_GROK_SESSIONS`, when set, replaces both. One call per turn. A turn's start comes from `turn_started` in the session's `events.jsonl` (its `turn_number` is 0-based, `usage.json` counts from 1), and a turn belongs to the segment holding most of its running time. Where no start time exists the turn is placed by its end and the usage row is flagged "turn granularity". `work --open` removes the other engine's markers from the child (Claude's `CLAUDECODE` and `CLAUDE_CODE_*` for a grok or codex child, grok's `GROK_AGENT` and `GROK_SESSION_ID` for a claude or codex child) and honours `GOVERN_GROK_BIN`, `GOVERN_CLAUDE_BIN` and `GOVERN_CODEX_BIN`, so a grok session opened from Claude records the engine grok.

**Approvals.** A Grok session cannot be verified, so `approve` is refused when `GROK_AGENT` or `GROK_SESSION_ID` is set (grok sets both itself in tool shells; probe 2026-10-14, so both stay markers), and also when any ancestor in the process chain is a process named `grok` or has one of those names in its environment (only names are read, never values). `--to auto` considers grok only when `GOVERN_GROK_BIN` or `grok` on PATH resolves. `govern ask` stays Codex-only. Tests use `test/fake-grok.ts`; none calls the real grok.

**Sealing.** A queued grok run gets a private, govern-owned `GROK_HOME` (`${XDG_STATE_HOME:-~/.local/state}/govern/grok-home`, or `GOVERN_GROK_HOME`), mode 0700, and a private empty `HOME`. The private home holds a symlink to the real `auth.json` (so the login works, and a token refresh that rewrites the file in place reaches the real file) and a minimal 0600 `config.toml` that turns off the Claude, Cursor and Codex compatibility layers (agents, hooks, mcps, rules, skills); it parses under `grok inspect`. After each run, if grok replaced the symlink with a regular file (a refresh by rename), `syncBackAuth` copies it over the real file when newer (0600, atomic) and restores the link. Whether grok refreshes by rename or in place was not verified live; the copy-back covers the rename case. The environment also removes `GROK_CONFIG`, `GROK_CONFIG_PATH`, `GROK_AGENT` and `GROK_SESSION_ID`, sets all ten `GROK_{CLAUDE,CURSOR}_{AGENTS,HOOKS,MCPS,RULES,SKILLS}_ENABLED` to 0 and sets `GROK_MEMORY=0`. Not closed: project-level config under the cwd is still read by grok (the denies above stop edits to it, not reads), built-in agents, bundled skills and the web tools. Not verified: a machine with user MCP servers configured (only the `MCPTool(*)` deny covers it), multi-turn session mapping beyond a two-turn probe, `--no-subagents`, `--disable-web-search`, the `WebSearch`/`WebFetch` tool names, and `--model` in a real dispatch. `--sandbox` fails closed on this host because bubblewrap is not installed, so it is not used. The fallback if a private home were not workable is `--deny 'MCPTool(*)'` alone, which is applied in any case.

---

## 4. Recommended order

1. **3.1 and 3.2, approvals.** These are small, and they close the hole in the one rule PURPOSE.md says is never traded away.
2. **3.3 and 3.4, profiles and the self-test.** These close the gap that started this work.
3. **3.5, reply checks.**
4. **3.10, generalisation.** Do it before more features add more PALS-specific defaults.
5. **3.6 and 3.7, the registry and machine cost.**
6. **3.8, allowances.** This needs 3.6 and 3.7.
7. **3.9, reaping.** This needs 3.6.
8. **3.11, recipe jobs.** This needs 3.6 to 3.9.

---

## 5. Not building

- **Cross-cloud failover, autoscaling or "cheapest cloud" placement (SkyPilot).** PURPOSE.md excludes scheduling clusters. The registry lets a person choose a place. govern does not choose for them.
- **A DAG engine (HTCondor DAGMan, Argo).** Process stages are already ordered, and the ordering is checked by gates. A general dependency graph would add a second ordering model.
- **Cohorts and quota borrowing between lanes (Kueue).** This is useful for many teams sharing a cluster, but it is too much machinery for "few hard rules". A lane that needs more asks, under 3.8.
- **Provider libraries for each cloud.** Shell commands in the registry use each provider's own CLI. govern stays free of provider dependencies.
- **Copying code from LiteLLM, Nomad or Slurm.** Their licences have not been verified (section 1). Their ideas can be borrowed, but not their code.
