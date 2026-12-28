#!/usr/bin/env python3
"""Pin the dispatch decision: the archetype sets the rung, and the spawn honours it.

Run: python3 test_orch_dispatch.py

One program opened every lane a rung above its archetype -- copied from the
previous brief, justified after the fact -- and spawned each on the provider
default, which happened to be that rung, so nothing ever looked wrong. Each
block below is one of the gaps that let it happen:

  1. The archetype is required and decides the start; above it is an
     escalation that needs a signal and a checkable pointer to its evidence.
  2. `open` resolves the rung to exact models, and a reviewer's exclude the
     author's whole lineage.
  3. Escalation has a scope: a task-scope one carries to a fresh lane from the
     same brief, an attempt-scope one does not.
  4. The spawn guard refuses a spawn or RETUNE that does not match the entry,
     and counts follow-up rounds.

No test framework, matching the plugin: one file, standard library only.
"""

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.realpath(__file__))
# This test intentionally opens many unrelated entries to exercise the model
# matrix; admission-limit behavior is tested independently.
os.environ.setdefault("ORCH_FANOUT_MAX", "100")
_spec = importlib.util.spec_from_file_location("orch", os.path.join(HERE, "orch.py"))
orch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(orch)
# Dispatch semantics are portable and must not inherit the developer machine's
# Claude policy; policy parsing itself has dedicated injected-path fixtures.
orch.availability_for = lambda repo: {
    "available": None, "match": "prefix", "denied": [], "paseo": None,
}

FAILURES = []


def check_same(name, got, want):
    ok = got == want
    if not ok:
        FAILURES.append(name)
    print("  %-66s %s" % (name, "ok" if ok else "FAIL"))
    if not ok:
        print("    got  %r\n    want %r" % (got, want))


def check_true(name, got):
    check_same(name, bool(got), True)


def run(repo, command, *rest):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = orch.main(["--repo", repo, command] + list(rest))
    return code, out.getvalue(), err.getvalue()


def hook(repo, tool, tool_input):
    """Run the spawn guard on one PreToolUse payload; its decision, or None."""
    orch._HOOK_PAYLOAD = {"tool_name": tool, "tool_input": tool_input, "cwd": repo}
    orch._HOOK_PAYLOAD_READ = True
    try:
        code, out, err = run(repo, "spawn-guard")
    finally:
        orch._HOOK_PAYLOAD, orch._HOOK_PAYLOAD_READ = None, False
    if not out.strip():
        return None
    return json.loads(out)["hookSpecificOutput"]


def denied(decision):
    return bool(decision) and decision.get("permissionDecision") == "deny"


def make_repo():
    root = tempfile.mkdtemp(prefix="orch-dispatch-")
    subprocess.run(["git", "init", "-q", root], check=True)
    return root


def write_brief(root, name="brief.md", **fields):
    lines = ["title: dispatch test", "worktree: %s" % root,
             "expected_artifacts:", "  - out.txt", "advances: none",
             "consumption: this test reads it"]
    lines += ["%s: %s" % (key, value) for key, value in fields.items()]
    path = os.path.join(root, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("---\n%s\n---\n\n# body\n" % "\n".join(lines))
    return path


def entry(root, ref):
    repo_key, _, _ = orch.repo_identity(root)
    program = orch.resolve_program(repo_key, None)
    data = orch.load_tracker(orch.tracker_path(repo_key, program, "root"))
    return orch.find_entry(data, ref)


# --------------------------------------------------------------------------- #
# 1. The archetype decides the start.
# --------------------------------------------------------------------------- #

root = make_repo()
code, out, err = run(root, "open", "--brief", write_brief(root, "none.md"))
check_true("a brief without an archetype is refused",
           code != 0 and "archetype" in err)
code, out, err = run(root, "open", "--brief",
                     write_brief(root, "odd.md", archetype="wizard"))
check_true("an archetype outside the catalogue is refused, naming the catalogue",
           code != 0 and "implementer" in err)

code, out, err = run(root, "open", "--brief",
                     write_brief(root, "impl.md", archetype="implementer"))
e_impl = out.strip()
check_same("an implementer with no model starts at economy",
           entry(root, e_impl)["model"], "economy")
check_same("and at the archetype's relative effort",
           entry(root, e_impl)["effort"], "default")
check_true("open resolves the rung to exact models",
           "claude-sonnet-5-6" in entry(root, e_impl)["resolved_models"])
check_same("Sonnet 5.6's economy policy resolves to medium thinking",
           entry(root, e_impl)["resolved_thinking_options"].get("claude-sonnet-5-6"),
           "medium")
check_same("an unannotated lane receives a persisted bounded contract",
           entry(root, e_impl)["limits"],
           {"max_model_calls": 40, "max_context_tokens": 150000,
            "max_cost_usd": 8.0, "checkpoint_every_calls": 20,
            "slice_id": "unsliced", "read_set": [], "write_set": []})
check_true("open prints the models and the label to spawn with",
           "claude-sonnet-5-6" in err and '"orch_entry": "%s"' % e_impl in err)
check_true("the resolution never offers a model above the rung",
           "claude-opus-5-6" not in entry(root, e_impl)["resolved_models"])

code, out, err = run(root, "open", "--brief",
                     write_brief(root, "copied.md", archetype="implementer",
                                 model="advanced"))
check_true("a rung copied into the brief above the start is refused",
           code != 0 and "escalation" in err)
code, out, err = run(root, "open", "--brief",
                     write_brief(root, "copied2.md", archetype="implementer",
                                 model="advanced"),
                     "--model-reason", "large network-state change")
check_true("a reason without evidence is still refused",
           code != 0 and "--evidence" in err)
code, out, err = run(root, "open", "--brief",
                     write_brief(root, "copied3.md", archetype="implementer",
                                 model="advanced"),
                     "--model-reason", "spans subsystems",
                     "--evidence", "field:subsystems")
check_true("evidence pointing at a brief field that is absent is refused",
           code != 0 and "subsystems" in err)
code, out, err = run(root, "open", "--brief",
                     write_brief(root, "copied4.md", archetype="implementer",
                                 model="advanced"),
                     "--model-reason", "spans subsystems",
                     "--evidence", "/nonexistent/report.md")
check_true("evidence naming a path that does not exist is refused",
           code != 0 and "neither" in err)

brief_wide = write_brief(root, "wide.md", archetype="implementer", model="advanced",
                         subsystems="[configurator, network state, persistence]")
code, out, err = run(root, "open", "--brief", brief_wide, "--model-reason",
                     "the change spans three subsystems",
                     "--evidence", "field:subsystems")
e_wide = out.strip()
check_same("a pre-dispatch escalation with named evidence opens", code, 0)
check_true("it resolves to advanced models only",
           entry(root, e_wide)["resolved_models"][0] == "claude-opus-5-6")
repo_key, _, _ = orch.repo_identity(root)
program = orch.resolve_program(repo_key, None)
log = orch.load_escalations(repo_key, program)
check_same("and it is in the escalation log, at open, task scope, with evidence",
           [(r["entry"], r["at_open"], r["scope"], r["evidence"]) for r in log],
           [(e_wide, True, "task", "field:subsystems")])
check_true("the roster names the tier and that it was justified",
           "TIER:advanced" in orch.entry_summary(entry(root, e_wide))
           and "NO-REASON" not in orch.entry_summary(entry(root, e_wide)))

code, out, err = run(root, "open", "--brief",
                     write_brief(root, "effort.md", archetype="verifier",
                                 effort="above-default"))
check_true("an effort above the archetype's is an escalation too",
           code != 0 and "effort above-default" in err)
code, out, err = run(root, "open", "--brief",
                     write_brief(root, "ver.md", archetype="verification"))
check_same("aliases resolve, and the verifier starts one below default",
           (entry(root, out.strip())["archetype"], entry(root, out.strip())["effort"]),
           ("verifier", "one-below-default"))
code, out, err = run(root, "open", "--brief",
                     write_brief(root, "long.md", archetype="implementer"),
                     "--long-context")
check_true("a long-context lane is an escalation",
           code != 0 and "long-context" in err)

# --------------------------------------------------------------------------- #
# 2. A reviewer comes from a different lineage than its author.
# --------------------------------------------------------------------------- #

code, out, err = run(root, "open", "--brief",
                     write_brief(root, "rev0.md", archetype="reviewer"))
check_true("a reviewer with no author is refused",
           code != 0 and "author_family" in err)
code, out, err = run(root, "open", "--brief",
                     write_brief(root, "rev1.md", archetype="adversarial-reviewer",
                                 author_family="claude-opus"))
rev = entry(root, out.strip())
check_same("a reviewer excludes the author's whole lineage",
           [m for m in rev["resolved_models"] if m.startswith("claude-")], [])
check_true("and still resolves at economy", "gpt-6.1-terra" in rev["resolved_models"])

hook(root, "mcp__paseo__create_agent",
     {"title": "w", "initialPrompt": "go", "provider": "claude/claude-sonnet-5-6",
      "labels": {"orch_entry": e_impl},
      "settings": {"modeId": "auto", "thinkingOptionId": "medium"}})
code, out, err = run(root, "open", "--brief",
                     write_brief(root, "rev2.md", archetype="reviewer", reviews=e_impl))
check_same("`reviews: <entry>` takes the author from what that lane spawned",
           entry(root, out.strip())["exclude_lineages"], ["claude"])
code, out, err = run(root, "open", "--brief",
                     write_brief(root, "rev3.md", archetype="reviewer"),
                     "--same-family-ok", "only claude reachable here")
check_true("--same-family-ok waives it and the roster says so",
           code == 0 and "SAME-FAMILY" in orch.entry_summary(entry(root, out.strip())))

# --------------------------------------------------------------------------- #
# 3. Escalation scope.
# --------------------------------------------------------------------------- #

root2 = make_repo()
brief2 = write_brief(root2, "lane.md", archetype="implementer")
e1 = run(root2, "open", "--brief", brief2)[1].strip()
code, out, err = run(root2, "escalate", e1, "--to", "advanced",
                     "--reason", "first pass came back with the scope wrong",
                     "--evidence", "entry:%s" % e1)
check_true("escalate without --scope is refused", code != 0 and "--scope" in err)
code, out, err = run(root2, "escalate", e1, "--to", "advanced", "--scope", "attempt",
                     "--reason", "first pass came back with the scope wrong")
check_true("escalate without --evidence is refused", code != 0 and "--evidence" in err)
for _self_field in ("model_reason", "escalation_evidence", "model", "effort",
                    "long_context", "MODEL"):
    code, out, err = run(root2, "escalate", e1, "--to", "advanced", "--scope",
                         "attempt", "--reason", "checking circular evidence",
                         "--evidence", "field:%s" % _self_field)
    check_true("evidence pointing at the escalation's own field %s is refused"
               % _self_field, code != 0 and "own claim" in err)
code, out, err = run(root2, "escalate", e1, "--to", "advanced", "--scope", "attempt",
                     "--reason", "first pass came back with the scope wrong",
                     "--evidence", "entry:%s" % e1)
check_same("an attempt-scope escalation records", code, 0)
check_same("and re-resolves the lane's models to the new rung",
           entry(root2, e1)["resolved_models"][0], "claude-opus-5-6")
code, out, err = run(root2, "open", "--brief",
                     write_brief(root2, "lane.md", archetype="implementer", model="advanced"))
check_true("an attempt-scope escalation does not carry to a fresh lane",
           code != 0)
run(root2, "escalate", e1, "--effort", "above-default", "--scope", "task",
    "--reason", "the argument is many hops deep", "--evidence", "entry:%s" % e1)
code, out, err = run(root2, "open", "--brief",
                     write_brief(root2, "lane.md", archetype="implementer",
                                 effort="above-default"))
check_same("a task-scope escalation carries to a fresh lane from the same brief",
           code, 0)
check_true("with the carried reason on record",
           "carried from" in (entry(root2, out.strip())["model_reason"] or ""))

# --------------------------------------------------------------------------- #
# 4. The spawn guard.
# --------------------------------------------------------------------------- #

root3 = make_repo()
e3 = run(root3, "open", "--brief", write_brief(root3, "g.md", archetype="implementer"))[1].strip()
spawn = {"title": "w", "initialPrompt": "go", "settings": {"modeId": "auto"}}

check_true("an unlabelled spawn is refused while an entry is pending",
           denied(hook(root3, "mcp__paseo__create_agent",
                       dict(spawn, provider="claude/claude-sonnet-5-6"))))
check_same("an agent labelled as not a lane is allowed",
           hook(root3, "mcp__paseo__create_agent",
                dict(spawn, provider="claude/claude-opus-5-6",
                     labels={"orch_entry": "none"})), None)
check_true("the provider default for an economy lane is refused",
           denied(hook(root3, "mcp__paseo__create_agent",
                       dict(spawn, provider="claude/claude-opus-5-6",
                            labels={"orch_entry": e3}))))
check_true("an alias is refused, because what it names drifts",
           denied(hook(root3, "mcp__paseo__create_agent",
                       dict(spawn, provider="claude/sonnet", labels={"orch_entry": e3}))))
check_true("a spawn with no mode is refused",
           denied(hook(root3, "mcp__paseo__create_agent",
                       {"title": "w", "initialPrompt": "go",
                        "provider": "claude/claude-sonnet-5-6",
                        "labels": {"orch_entry": e3}})))
check_true("Sonnet 5.6 without its resolved medium effort is refused",
           denied(hook(root3, "mcp__paseo__create_agent",
                       dict(spawn, provider="claude/claude-sonnet-5-6",
                            labels={"orch_entry": e3}))))
check_true("Sonnet 5.6 at provider-default high is refused for economy work",
           denied(hook(root3, "mcp__paseo__create_agent",
                       dict(spawn, provider="claude/claude-sonnet-5-6",
                            labels={"orch_entry": e3},
                            settings={"modeId": "auto", "thinkingOptionId": "high"}))))
check_true("a long-context variant is refused without its escalation",
           denied(hook(root3, "mcp__paseo__create_agent",
                       dict(spawn, provider="claude/claude-sonnet-5-6[1m]",
                            labels={"orch_entry": e3}))))
check_same("the resolved model, labelled, in the recorded mode, is allowed",
           hook(root3, "mcp__paseo__create_agent",
                dict(spawn, provider="claude/claude-sonnet-5-6",
                    labels={"orch_entry": e3},
                    settings={"modeId": "auto", "thinkingOptionId": "medium"})), None)
check_same("and what was spawned is recorded on the entry",
           entry(root3, e3)["spawned_model"], "claude-sonnet-5-6")

run(root3, "update", e3, "--agent-id", "agent-3")
run(root3, "escalate", e3, "--effort", "above-default", "--scope", "attempt",
    "--reason", "the first pass cannot establish the required invariant",
    "--evidence", "entry:%s" % e3)
check_same("a justified Sonnet effort escalation resolves to high",
           entry(root3, e3)["resolved_thinking_options"].get("claude-sonnet-5-6"),
           "high")
check_true("a RETUNE cannot leave Sonnet at medium after its high escalation",
           denied(hook(root3, "mcp__paseo__update_agent",
                       {"agentId": "agent-3",
                        "settings": {"thinkingOptionId": "medium"}})))
check_same("a justified Sonnet high RETUNE is allowed",
           hook(root3, "mcp__paseo__update_agent",
                {"agentId": "agent-3",
                 "settings": {"thinkingOptionId": "high"}}), None)
_cleared = hook(root3, "mcp__paseo__update_agent",
                {"agentId": "agent-3", "settings": {"model": None}})
check_true("a RETUNE that clears the model onto the provider default is refused",
           denied(_cleared) and "provider default" in _cleared["permissionDecisionReason"])
check_true("a RETUNE above the recorded rung is refused",
           denied(hook(root3, "mcp__paseo__update_agent",
                       {"agentId": "agent-3", "settings": {"model": "claude-opus-5-6"}})))
run(root3, "escalate", e3, "--to", "advanced", "--scope", "attempt",
    "--reason", "guard cannot be made to go red", "--evidence", "entry:%s" % e3)
check_true("after `orch escalate`, Opus still needs its mapped thinking option",
           denied(hook(root3, "mcp__paseo__update_agent",
                       {"agentId": "agent-3", "settings": {"model": "claude-opus-5-6"}})))
check_same("and with it the same RETUNE is allowed",
           hook(root3, "mcp__paseo__update_agent",
                {"agentId": "agent-3", "settings": {"model": "claude-opus-5-6",
                                                    "thinkingOptionId": "high"}}), None)

advice = [hook(root3, "mcp__paseo__send_agent_prompt",
               {"agentId": "agent-3", "prompt": "round"})
          for _ in range(orch.LANE_ROUNDS_MAX + 1)]
check_same("follow-up rounds within the limit are silent",
           advice[:orch.LANE_ROUNDS_MAX], [None] * orch.LANE_ROUNDS_MAX)
check_true("the round past the limit advises a fresh agent, without blocking",
           advice[-1] and not denied(advice[-1])
           and "fresh agent" in advice[-1]["additionalContext"])
check_true("and the roster counts the rounds",
           "ROUNDS:%d" % (orch.LANE_ROUNDS_MAX + 1) in orch.entry_summary(entry(root3, e3)))

e4 = run(root3, "open", "--brief", write_brief(root3, "o.md", archetype="doc-writer"))[1].strip()
check_same("an override label lets a mismatched spawn through",
           hook(root3, "mcp__paseo__create_agent",
                dict(spawn, provider="claude/claude-opus-5-6",
                     labels={"orch_entry": e4, "orch_override": "haiku is down"})), None)
check_true("and the roster flags both the override and the mismatch",
           "SPAWN-OVERRIDE" in orch.entry_summary(entry(root3, e4))
           and "TIER-MISMATCH:claude-opus-5-6" in orch.entry_summary(entry(root3, e4)))

e5 = run(root3, "open", "--brief", write_brief(root3, "m.md", archetype="implementer"))[1].strip()
run(root3, "update", e5, "--spawned-model", "claude-opus-5-6")
check_true("--spawned-model records a spawn no hook saw, and the roster compares it",
           "TIER-MISMATCH:claude-opus-5-6" in orch.entry_summary(entry(root3, e5)))

# --------------------------------------------------------------------------- #
# 5. Claude Code's native subagents: no labels, so the entry rides in the prompt.
# --------------------------------------------------------------------------- #

_agents = tempfile.mkdtemp(prefix="orch-agents-")
for _name, _model in (("claude-sonnet-5-6", "claude-sonnet-5-6"),
                      ("claude-opus-5-6", "claude-opus-5-6"),
                      ("inherits", "inherit")):
    with open(os.path.join(_agents, _name + ".md"), "w") as fh:
        fh.write('---\nname: "%s"\ndescription: "t"\nmodel: "%s"\n---\n' % (_name, _model))
_env_saved = {k: os.environ.get(k) for k in ("ORCH_AGENTS_DIR", "CLAUDECODE")}
os.environ["ORCH_AGENTS_DIR"] = _agents
os.environ["CLAUDECODE"] = "1"
try:
    root4 = make_repo()
    code, out, err = run(root4, "open", "--brief",
                         write_brief(root4, "a.md", archetype="implementer"))
    e6 = out.strip()
    check_true("under Claude Code, open prints the model alias and prompt marker",
               "model sonnet" in err and "`orch_entry: %s`" % e6 in err)

    def agent(**tool_input):
        tool_input.setdefault("description", "lane")
        return hook(root4, "Agent", tool_input)

    marked = "orch_entry: %s\nDo the work in the brief." % e6
    check_true("a subagent naming no entry is refused while one is pending",
               denied(agent(prompt="do the work", subagent_type="claude-sonnet-5-6")))
    check_same("a subagent marked `orch_entry: none` is allowed",
               agent(prompt="orch_entry: none\nlook something up"), None)
    _inherit = agent(prompt=marked)
    check_true("a lane subagent with no model inherits the session's, and is refused",
               denied(_inherit) and "inherits" in _inherit["permissionDecisionReason"])
    check_true("the refusal names what to spawn with instead",
               "model sonnet" in _inherit["permissionDecisionReason"])
    check_true("an agent type that pins no model is refused the same way",
               denied(agent(prompt=marked, subagent_type="inherits")))
    check_true("an agent definition on the wrong rung is refused",
               denied(agent(prompt=marked, subagent_type="claude-opus-5-6")))
    check_true("the `opus` alias is refused for an economy lane",
               denied(agent(prompt=marked, model="opus")))
    check_same("the agent definition for the resolved model is allowed",
               agent(prompt=marked, subagent_type="claude-sonnet-5-6"), None)
    check_same("and the spawn is recorded, via the Agent tool",
               (entry(root4, e6)["spawned_model"], entry(root4, e6)["spawned_via"]),
               ("claude-sonnet-5-6", "agent-tool"))
    check_same("a spawned lane no longer counts as pending for the next subagent",
               hook(root4, "Agent", {"description": "x", "prompt": "unrelated"}), None)

    e7 = run(root4, "open", "--brief",
             write_brief(root4, "b.md", archetype="implementer"))[1].strip()
    check_same("an override line in the prompt lets a mismatch through",
               agent(prompt="orch_entry: %s\norch_override: sonnet quota is out\ngo" % e7,
                     subagent_type="claude-opus-5-6"), None)
    check_true("and the roster shows it",
               "SPAWN-OVERRIDE" in orch.entry_summary(entry(root4, e7)))
finally:
    for _k, _v in _env_saved.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v

# --------------------------------------------------------------------------- #
# 6. Program budget admission reserves an open lane before it spends.
# --------------------------------------------------------------------------- #

root5 = make_repo()
run(root5, "open", "--brief", write_brief(root5, "first.md", archetype="implementer"))
run(root5, "budget", "--set", "10")
code, out, err = run(root5, "open", "--brief",
                     write_brief(root5, "second.md", archetype="implementer"))
check_true("a second lane is refused when reservations exceed the budget",
           code != 0 and "budget admission refused" in err)

# A broken tracker must not turn the guard into a wall: exit 2 is a refusal to
# Claude Code, so the guard's own failure has to let the call through.
repo_key3, _, _ = orch.repo_identity(root3)
program3 = orch.resolve_program(repo_key3, None)
with open(orch.tracker_path(repo_key3, program3, "root"), "w") as fh:
    fh.write("{not json")
orch._HOOK_PAYLOAD = {"tool_name": "mcp__paseo__create_agent", "cwd": root3,
                      "tool_input": dict(spawn, provider="claude/claude-opus-5-6",
                                         labels={"orch_entry": e3})}
orch._HOOK_PAYLOAD_READ = True
try:
    code, out, err = run(root3, "spawn-guard")
finally:
    orch._HOOK_PAYLOAD, orch._HOOK_PAYLOAD_READ = None, False
check_same("an unreadable tracker fails open: exit 0, no decision",
           (code, out.strip()), (0, ""))

print()
# RUNTIME-MISMATCH: what Paseo says the harness started, against the plan.
_paseo = tempfile.mkdtemp(prefix="paseo-home-")
os.makedirs(os.path.join(_paseo, "agents", "ws"))
with open(os.path.join(_paseo, "agents", "ws", "agent-rt.json"), "w") as fh:
    json.dump({"config": {"model": "claude-sonnet-5-6"},
               "runtimeInfo": {"model": "claude-opus-5-6"}}, fh)
os.environ["PASEO_HOME"] = _paseo
_rt = {"status": "pending", "agent_id": "agent-rt", "mode": "auto",
       "resolved_models": ["claude-sonnet-5-6"]}
check_true("a lane running another model than planned is flagged",
           "RUNTIME-MISMATCH:claude-opus-5-6" in orch.entry_flags(_rt))
check_true("a lane running the planned model is not",
           not any(f.startswith("RUNTIME-MISMATCH") for f in
                   orch.entry_flags(dict(_rt, resolved_models=["claude-opus-5-6"]))))
check_true("no Paseo record, no flag",
           not any(f.startswith("RUNTIME-MISMATCH") for f in
                   orch.entry_flags(dict(_rt, agent_id="missing"))))
del os.environ["PASEO_HOME"]

# --------------------------------------------------------------------------- #
# Family position: `open` ranks as `spend models` does, and keeps doing so.
# --------------------------------------------------------------------------- #

root9 = make_repo()


def open_lane(name, *rest, **fields):
    code, out, err = run(root9, "open", "--brief", write_brief(root9, name, **fields),
                         *rest)
    return code, (entry(root9, out.strip()) if code == 0 else None), err


_AUTHORS = ("claude-opus", "gpt", "[claude-opus, gpt-sol]")
_spend = orch._spend_module()
_options = orch.catalogue()
_catalog_file = os.path.join(root9, "catalog.json")
with open(_catalog_file, "w", encoding="utf-8") as fh:
    json.dump({"models": [{"slug": row["id"]} for row in _options["models"]]}, fh)


def spend_models(archetype, authors):
    done = subprocess.run(
        [sys.executable, orch.find_spend(), "models", "--archetype", archetype,
         "--exclude-family", authors.strip("[]"), "--catalog", _catalog_file,
         "--harness", "cursor", "--format", "json"],
        capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    return [row["model"] for row in json.loads(done.stdout)["models"]]
for _archetype, _want in (
        ("reviewer",
         ["gpt-6.2-sol", "claude-sonnet-5-6", "gemini-3.8-flash"]),
        ("composite-reviewer", ["gemini-4-neon"] * 3)):
    got, agree = [], []
    for n, authors in enumerate(_AUTHORS):
        code, lane, err = open_lane("t-%s-%d.md" % (_archetype, n),
                                    archetype=_archetype, author_family=authors)
        got.append(lane["resolved_models"][0])
        agree.append(lane["resolved_models"] == spend_models(_archetype, authors))
    check_same("orch open: %s across the three author sets" % _archetype, got, _want)
    check_same("orch open and spend models give %s the same list" % _archetype,
               agree, [True] * 3)

code, lane, err = open_lane("comp.md", archetype="pr-reviewer", author_family="claude")
check_same("a composite review starts advanced with no escalation reason",
           (code, lane["model"], lane["start_rung"], lane["model_reason"]),
           (0, "advanced", "advanced", None))
check_true("and the roster does not flag its declared start",
           not any(f.startswith("TIER:") for f in orch.entry_flags(lane)))
code, lane, err = open_lane("comp-none.md", archetype="composite-reviewer")
check_true("a composite review with no author is refused",
           code != 0 and "author_family" in err)

block = write_brief(root9, "block.md", archetype="reviewer")
with open(block, encoding="utf-8") as fh:
    _text = fh.read()
with open(block, "w", encoding="utf-8") as fh:
    fh.write(_text.replace("title:", "author_family:\n  - claude-opus\n  - gpt\ntitle:", 1))
code, out, err = run(root9, "open", "--brief", block)
check_same("a block list names several authors",
           entry(root9, out.strip())["exclude_lineages"], ["claude", "gpt"])
code, lane, err = open_lane("flags.md", "--author-family", "claude",
                            "--author-family", "gpt", archetype="reviewer")
check_same("--author-family repeats", lane["exclude_lineages"], ["claude", "gpt"])

_authored = []
for n, model in enumerate(("claude-sonnet-5-6", "gpt-6.1-terra")):
    code, lane, err = open_lane("a%d.md" % n, archetype="implementer")
    run(root9, "update", lane["entry"], "--spawned-model", model)
    _authored.append(lane["entry"])
code, lane, err = open_lane("both.md", archetype="reviewer",
                            reviews="[%s]" % ", ".join(_authored))
check_same("`reviews:` naming two lanes excludes both authors",
           lane["exclude_lineages"], ["claude", "gpt"])
code, lane, err = open_lane("half.md", archetype="reviewer",
                            reviews="[%s, e999]" % _authored[0])
check_true("one unresolvable `reviews:` entry is refused, not dropped",
           code != 0 and "e999" in err)

code, lane, err = open_lane("pasted.md", archetype="reviewer",
                            author_family="claude/claude-sonnet-5-6")
check_same("a provider/model author is excluded", lane["exclude_lineages"], ["claude"])

# Two programs each have an e1; `reviews:` means the one in this lane's program.
root10 = make_repo()
for program, model in (("alpha", "claude-sonnet-5-6"), ("zeta", "gpt-6.1-terra")):
    run(root10, "open", "--program", program, "--brief",
        write_brief(root10, "%s.md" % program, archetype="implementer"))
    run(root10, "update", "e1", "--program", program, "--spawned-model", model)
code, out, err = run(root10, "open", "--program", "alpha", "--brief",
                     write_brief(root10, "r.md", archetype="reviewer", reviews="e1"))
check_true("`reviews:` reads this program's entry, not a same-numbered one elsewhere",
           code == 0 and "[excluding lineage claude]" in err)

_emptied = {"entry": "e1", "model": "frontier", "resolved_models": [],
            "exclude_lineages": ["gpt"]}
check_true("an empty resolution with exclusions refuses the spawn",
           orch._check_resolved(_emptied, "gpt-6.3-astra", False, "gpt-6.3-astra", "spawn"))
check_same("one with no exclusions stays unenforced, as before",
           orch._check_resolved(dict(_emptied, exclude_lineages=[]), "gpt-6.3-astra",
                                False, "gpt-6.3-astra", "spawn"), None)

_saved_availability = orch.availability_for
orch.availability_for = lambda repo: {
    "available": None, "match": "prefix", "denied": ["claude-sonnet-5-6",
                                                     "claude-haiku-5-5"], "paseo": None}
code, lane, err = open_lane("denied.md", archetype="reviewer", author_family="gpt")
check_true("an intended lineage that policy rules out falls to the next, visibly",
           lane["resolved_models"][0] == "gemini-3.8-flash"
           and "claude is the secondary lineage" in err and "using gemini" in err)
orch.availability_for = _saved_availability

# escalate keeps position and exclusions. Preferences are reordered so position
# order and preference order disagree; otherwise this could not fail.
_saved_preferences = _options["preferences"]
_options["preferences"] = dict(_saved_preferences,
                               advanced=["claude-opus-5-6", "gemini-4-neon",
                                         "gpt-6.3-astra"])
code, lane, err = open_lane("esc.md", archetype="reviewer", author_family="claude")
code, out, err = run(root9, "escalate", lane["entry"], "--to", "advanced",
                     "--scope", "attempt", "--reason", "missed a many-hop interaction",
                     "--evidence", "entry:%s" % lane["entry"])
lane = entry(root9, lane["entry"])
check_same("an escalated reviewer still ranks by position, not preference",
           lane["resolved_models"][:2], ["gpt-6.3-astra", "gemini-4-neon"])
check_same("and still excludes the author",
           [m for m in lane["resolved_models"] if m.startswith("claude-")], [])
_options["preferences"] = _saved_preferences

code, lane, err = open_lane("esc-comp.md", archetype="composite-reviewer",
                            author_family="[claude, gpt]")
code, out, err = run(root9, "escalate", lane["entry"], "--to", "frontier",
                     "--scope", "attempt", "--reason", "could not hold the composite",
                     "--evidence", "entry:%s" % lane["entry"])
check_true("escalating to a rung with nothing independent is refused",
           code != 0 and "no usable candidate" in err)
check_same("and leaves the entry as it was",
           entry(root9, lane["entry"])["model"], "advanced")

code, lane, err = open_lane("waived.md", archetype="reviewer", author_family="claude",
                            same_family_ok="only claude can be spawned here")
check_true("a waived reviewer may use the author's lineage, ranked behind the others",
           lane["resolved_models"][0] == "gpt-6.2-sol"
           and "claude-sonnet-5-6" in lane["resolved_models"]
           and lane["exclude_lineages"] == [])


# --------------------------------------------------------------------------- #
# A default-effort lane carries the maker's default, not the host's.
# --------------------------------------------------------------------------- #

root9 = make_repo()
code, lane, err = open_lane("eff-r.md", archetype="reviewer", author_family="claude")
check_true("open prints Sol's default as medium", "gpt-6.2-sol=medium" in err)
check_true("and names the unmapped candidate, without refusing",
           code == 0 and "no effort mapping for kimi-k2.7-code:" in err)
check_true("no shared thinkingOptionId is suggested when a candidate has no map",
           '"thinkingOptionId"' not in err)
code, comp, err = open_lane("eff-c.md", archetype="composite-reviewer",
                            author_family="claude")
check_true("a composite review prints Neon high and Kimi K3 max",
           "gemini-4-neon=high" in err and "kimi-k3=max" in err)


def spawn_sol(thinking):
    settings = {"modeId": "auto"}
    if thinking:
        settings["thinkingOptionId"] = thinking
    return hook(root9, "mcp__paseo__create_agent",
                {"title": "w", "initialPrompt": "go", "provider": "cursor/gpt-6.2-sol",
                 "labels": {"orch_entry": lane["entry"]}, "settings": settings})


check_true("the guard refuses Sol with no thinking option", denied(spawn_sol(None)))
check_true("and Sol at the host's high", denied(spawn_sol("high")))
check_true("and admits medium", not denied(spawn_sol("medium")))

if FAILURES:
    print("  %d FAILURE(S): %s" % (len(FAILURES), ", ".join(FAILURES)))
    sys.exit(1)
print("  all pass")
