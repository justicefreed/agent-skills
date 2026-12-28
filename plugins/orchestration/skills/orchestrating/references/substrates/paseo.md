# Adapter — Paseo

**Read the `paseo` skill for the tool surface.** It is maintained by the vendor and covers projects,
workspaces, workspace scripts, agents, profiles, provider discovery, schedules and heartbeats. Do
not restate it here; a duplicated tool table goes stale the first time the API moves.

This file holds only the **delta**: verb mapping, semantics the vendor skill does not state, and
orchestration policy.

## Claude model availability

When `orch open` resolves a Claude candidate, it respects the machine's Claude Code
`availableModels`/managed `deniedModels` policy and this provider's static `models` list when
present (plus `additionalModels`). It does not apply either list to Cursor, Codex, or another
provider. `orch models check` reports policy/catalogue drift before dispatch; missing local config
is unrestricted.

## Verb map

| Verb | Call | Semantics | Evidence |
|---|---|---|---|
| `SPAWN` | `create_agent` (`title`, `provider`, `initialPrompt`, `settings`, `workspaceId`) | agent-scoped calls create *your* subagent; omit `workspaceId` for your own workspace. **Always pass `settings.modeId`** — see below | documented |
| `ISOLATE` | `create_workspace` (`isolation: "worktree"`, `mode: branch-off\|checkout-branch\|checkout-pr`, `background: true`) | **placement never changes parentage** — a cross-workspace child is still your subagent. **Always pass `background: true`**: this is the user's standing instruction, which is the explicit ask the tool's own description waits for. It hides lane workspaces from the default sidebar so the human can tell them from their own; omitting it inherits *your* workspace's value | documented |
| `POLL` | `get_agent_status` → `status`, `activeTurn`, `attentionReason`, `pendingPermissions` | the only reliable idle/running signal available. `status: running` with a non-empty `pendingPermissions` is a **stalled** worker, not a working one | observed |
| `HARVEST` | the finish notification's `agent-response`, plus artifacts on disk | | documented |
| `CLOSE` | `archive_agent` | interrupts if running. Leaves the workspace and the worktree behind — use `RECLAIM` for a lane that got its own | documented |
| `RECLAIM` | `archive_workspace` | archives **everything the workspace owns**: live agents, stored agent records, terminals. For a Paseo-owned worktree it then runs the teardown commands and **deletes the worktree directory**, unless another active workspace still references that path. The branch is recorded and the worktree is restorable; the uncommitted tree is not | daemon source |
| `ESCALATE` | worker → parent; see `../messaging.md` for the safe path | | observed |
| `PEER` | see `../messaging.md`; **default to artifact reads instead** | | observed |
| `RETUNE` | `update_agent` (`settings.model`, `thinkingOptionId`, `modeId`) | changes config on a **running** agent; does not touch instructions | documented |
| `WAKE` | `create_heartbeat` | prompts *you* on a cadence; no update tool — delete and recreate. Pair every create with `orch wake register --id <heartbeat id>`, and `delete_heartbeat` with `orch wake clear` | documented |
| `SCHEDULE` | `create_schedule` | spawns a **fresh** agent per firing | documented |
| `ROTATE` | `create_workspace` (`isolation: "local"`, predecessor directory), then `create_agent` with that new `workspaceId`; the successor calls `archive_agent` on you | the new local workspace shares the predecessor's checkout, while Paseo opens the child as a visible tab in that workspace | documented |

On `ROTATE`, three Paseo facts do the deciding. `archive_agent` **interrupts if running**, so an agent
that archives itself never reaches its next line and cannot observe the result — the successor must
be the one to call it. A same-workspace child lives in the Subagents track; a child placed in another
workspace opens as a tab in that workspace. Create a **fresh local workspace at the predecessor's
current directory**, then pass its returned `workspaceId` to `create_agent`. Local workspaces may
share a directory, so the successor remains in the same checkout and satisfies `orch rotate claim`'s
same-worktree check. Pass `initialPrompt` verbatim from `orch rotate begin`. Full order in
`../rotation.md`.

## The review queue — why `RECLAIM` is the only lever

Every lane you spawn ends up in the subagents pill as *"N ready to review"*, and none of them were
ever meant for the human. That count is **derived state, not a read flag**. The daemon buckets an
agent in order — `needs_input` when a permission is pending, `failed` on error, `running` while
running, then `attention` when its `requiresAttention` is set, else `done` — and sets
`requiresAttention` when a turn ends on an agent nobody is focused on. That is the definition of a
finished worker.

**There is no mark-as-read you can call.** The daemon does have `clear_agent_attention` and
`workspace.clear_attention.request`, both accepting an id or an array of them, but only the desktop
client sends them: neither MCP nor the `paseo` CLI exposes either one. Do not go around that by
speaking the daemon socket — it is an unversioned internal message behind the CLI's own pairing.

So reclaiming *is* the acknowledgement. An archived agent is off the active list and cannot be in any
bucket, which is why `closeout.md` puts `RECLAIM` in the close step rather than in housekeeping. Two
built-ins are worth knowing and neither replaces it:

- `create_agent_request.autoArchive` archives an agent — and the worktree it created — at its **first**
  turn end. Not exposed by MCP `create_agent` or by `paseo run`, and wrong for any lane you intend to
  message twice.
- `daemon.autoArchiveAfterMerge` in `~/.paseo/config.json` (default `false`) archives a worktree once
  its PR is observed merged. Global and merge-triggered, so it covers lanes that land through a PR
  and no others. Free when it applies.

## Session mode — the one setting whose default is wrong

`../delegation.md` decides *which* mode a worker gets. Two Paseo facts decide how you pass it.

**Omitting `settings.modeId` does not give you the provider's advertised default.** `list_providers`
reports `defaultMode: auto` for `claude` and `claude-cursor`. A worker created with no `settings`
nevertheless comes up `currentModeId: "default"` — whose label is **Always Ask**. Observed directly
on four subagents halted at the same moment: three on the first `Read` of their own brief, one on a
reference the brief sent it to. Pass the id explicitly, every time; `orch open` prints the fragment.

**Mode ids are provider-specific, and `inspect_provider` is the only authority.** Do not guess one
from a label. As observed: `claude` and `claude-cursor` expose `plan`, `default` (Always Ask),
`acceptEdits`, `auto`, `bypassPermissions`; `cursor` exposes `agent`, `plan`, `ask` plus an
`auto_accept` toggle under `features` that is **off** by default, so a Cursor worker prompts on ACP
requests until it is turned on.

### Catching one that got through

A stalled worker reports `status: running` with an empty `attentionReason`, so nothing about its
lifecycle looks wrong and it is indistinguishable from a worker thinking hard. The permission request
is the only tell:

| Want | Call |
|---|---|
| Sweep every worker at once | `list_pending_permissions` — returns the request, the agent, and a suggested allow rule |
| One worker | `get_agent_status` → `pendingPermissions` |
| Be told as it happens | leave `notifyOnFinish` true at `SPAWN`; it fires on **needs permission** as well as on finish |

Treat that notification as a **defect report, not a question to answer and forget**. Answering it
clears one prompt and leaves the cause in place, so make the two repairs as well: `update_agent`
(`settings.modeId`) or `set_agent_mode` on the running worker, and `orch permissions --install` so
the brief read stops prompting for every worker after this one. Then `orch update <e> --mode <id>`,
so the tracker stops claiming a mode the worker is not in.

Answering on the human's behalf is a judgement, not a formality — the rule in `../messaging.md` about
laundering permission decisions applies to your own subagents too. A read of a brief you wrote is
yours to approve. Anything else goes to the human.

## Send semantics — verified by experiment

Three send paths were tested against workers running a 20-step, externally-logged task. Interrupting
prompts were injected mid-task and the log inspected for steps completed afterwards. An
uninterrupted control completed all 20.

| Path | Result | Evidence |
|---|---|---|
| `send_agent_prompt` | **interrupts and replaces.** Task abandoned at step 4; the agent then reported success and went idle | observed |
| `paseo send <id> --no-wait` | **interrupts and replaces.** Task abandoned at step 5. `--no-wait` is caller-side ("return immediately without waiting"), not receiver-side queueing | observed |
| Harness-native peer message | **queues**; drained after the worker's turn ended. All 20 steps completed, *then* the message | observed |

**There is no queue path in Paseo's own send surface.** Desktop-app queueing is implemented
client-side: the app holds the message in its own session store, subscribes to an agent-stopped-
running event, and then performs an ordinary send, guarded against double-drain. It is not a daemon
capability and is not exposed over MCP or the CLI.

Two consequences:

- **A destructive send reports success.** The agent's own report cannot distinguish "did the new
  thing" from "did the new thing and abandoned 15 steps." Only an external artifact reveals it.
- **Deferred send is reproducible, and provider-agnostic.** Hold the message in the tracker
  (`pending_message`) and send it when the finish notification fires. Unlike the native peer-message
  path this works for workers on *any* provider, not just Claude-hosted ones. Drain **one** message
  per notification behind an in-flight guard, and verify after sending that the turn which started
  is yours — there is no atomic send, so a lost race looks exactly like a delivery.

## Inbox drain paths

Paseo-hosted Claude agents get the turn-end hook from this skill's front matter, unchanged — that is
the baseline and needs no Paseo-specific setup. For agents on providers with no turn-end hook, or for
a target sitting idle with no turn coming, install `../../assets/paseo-inbox-plugin/`: a daemon-side
plugin that injects `ORCH_INBOX_TARGET` on session open and drains on `agent.turn_ended`.

The same plugin is also how a Paseo-hosted agent gets an early auto-compact window: it asks
`orch compaction window` at session open and sets `CLAUDE_CODE_AUTO_COMPACT_WINDOW` only for a
long-lived role on a Claude Code provider (`claude`, `claude-cursor`) with a safe measured number.
Nothing else can set that variable — it is read at launch, so no running session can change its own
window. See `../cost.md`.

Two facts about it worth knowing before relying on it. There is **no idle event and no timer** in the
plugin API, so an agent that never takes another turn never drains — the orchestrator must peek on
its behalf. And its pre-delivery settle delay is a mitigation, not a lock: a human message arriving
inside that window can still race it.

## Lean lane profile for Claude workers

A Paseo Claude worker's context floor is mostly plugins, not work: measured, a lane opened at a
53K floor that included the claude-mem context injection (~18K chars), the skills listing (~30K
chars), Serena's session-start text (~8K chars) and the `explanatory-output-style` plugin. The
`claude` provider launches Claude Code through a command you can replace, so the bundled launcher
strips the two plugins that only inflate a lane:

```json
{
  "agents": {
    "providers": {
      "claude": {
        "command": ["<installed skill dir>/assets/lane-profile/claude-lane"],
        "env": {"ENABLE_STOP_REVIEW": "0"}
      }
    }
  }
}
```

in `~/.paseo/config.json`. The built-in `claude` provider accepts a `command` array, which replaces
the launched binary, and an `env` map. The launcher only affects agents whose cwd is under a lane
root (Paseo worktrees, `CLAUDE_LANE_ROOTS`); it locates the real `claude` binary and injects
`assets/lane-profile/lane-settings.json`, which disables the `claude-mem` observer and injection and
the `explanatory-output-style` plugin. The launcher matches by directory (lane roots), which is looser than the tracker's entry-based
definition of a lane: a session under a lane root that has no open entry still gets the profile.
Serena and the skills listing are deliberately left on:
Serena's tools can reduce reads, and the skills listing has no per-session off switch.
`ENABLE_STOP_REVIEW=0` disables the security-guidance plugin's per-stop LLM review for Paseo agents
while its commit/push reviews stay on. `scripts/link-skills.sh` keeps the installed copy current.

## Policy

- **Profiles first.** Call `list_profiles` and read every profile's `notes` before choosing how to
  launch. Materialise the chosen profile into the create call; there is no profile parameter. If no
  profile fits, fall back to `../delegation.md`'s archetype catalog **and tell the user you fell
  back**. A profile is launch configuration only — never record it as a worker's current state,
  because `RETUNE` can have changed it since.
- **Effort dials are model- and host-dependent.** `list_models` reports thinking options for
  Claude and for Cursor-hosted models, and a host's default can differ from the maker's (`rungs.md`,
  *Effort defaults*). An archetype's effort is a policy level: when its selected catalogue model maps
  that level to an option, pass the exact `thinkingOptionId` `orch open` prints. The spawn guard
  rejects omission or mismatch. An archetype's "model and effort" collapses to model alone where no
  option is declared.
- **Cross-family work is spawned here**, not through a harness's native subagents (`rungs.md`,
  *Reviewing*).
- **Session-name mapping is undocumented.** A worker's agent id does not reveal its harness session
  name, and the mapping is needed for native messaging. Have each worker report its own session name
  in its first message and record it at dispatch.
- **Detach is a human gesture** in the subagents track. A CLI `agent detach` exists, but do not
  encode independence as part of a spawn.
- **One worker per worktree.** Two agents writing one tree corrupts work. `ISOLATE` or serialise.

## Known unknowns

Record these rather than guessing, and update with evidence:

- **`SELF_RETUNE` is unsupported for rollout.** `update_agent` proves only
  worker `RETUNE`; no exposed, trusted lifecycle operation can select a root
  model or effort before its next inference or restore the previous selection
  before the following ordinary inference. Root addressability, update timing,
  atomic model/effort application, state preservation, durable recovery, and
  usage-category telemetry remain unknown. `ROTATE` is replacement, not
  self-retuning. Evidence: `docs/self-switching-paseo-feasibility-research.md`
  and `docs/self-switching-paseo-lifecycle-research.md`.
- Whether the desktop client's queued messages survive an app restart.
- Whether a worker can read its own agent id from inside its session (assume **no**; parent-minted
  identifiers are used instead).
- Whether `cancel_agent` followed immediately by a send is race-free against an in-flight tool call.
