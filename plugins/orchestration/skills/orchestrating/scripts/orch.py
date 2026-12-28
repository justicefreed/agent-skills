#!/usr/bin/env python3
"""orch - dispatch tracker for the `orchestrating` skill.

Holds the one thing an orchestrator cannot re-derive: what it commissioned, under
what brief, and what it intends to do with the result. Everything derivable --
above all worker liveness -- is deliberately absent, because a stored copy of
derivable state competes with the source of truth and wins on cost.

Design constraints this file enforces (see docs/DESIGN.md):

* Working set, not a log. Open dispatches only; entries are deleted when their
  output is consumed. An entry you cannot close is an output nobody consumed.
* One writer per file. Each orchestrator owns exactly one tracker file, so
  mutation needs no locking -- only atomic replacement.
* Parent-minted ids. A child never mints its own tracker id; that is what keeps
  ordinals collision-free. Recovery is a read, never a mint.
* Substrate-agnostic. This script never calls an agent daemon or harness. Where
  a command needs substrate facts (e.g. which agents are alive), the caller
  supplies them. That boundary is why the skill's adapters stay swappable.

Python 3.9+, standard library only.
"""

import argparse
import functools
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

import model_availability

SCHEMA_VERSION = 1

# Fields a brief's front matter must supply. These are the fields that make an
# orphaned worker recoverable and its output consumable; anything else is
# provenance and lives in the brief body.
REQUIRED_BRIEF_FIELDS = (
    "title",
    "worktree",
    "expected_artifacts",
    "advances",
    "consumption",
    # Required because it is the one field that decides what a lane costs. As
    # provenance it was ignored: every lane in one program started a rung above
    # its archetype, copied from the previous brief's front matter.
    "archetype",
)
OPTIONAL_BRIEF_FIELDS = (
    "model",
    "model_reason",
    "escalation_evidence",
    "effort",
    "long_context",
    "author_family",
    "reviews",
    "same_family_ok",
    "mode",
    "progress_artifact",
    "tracker_id",
    "parent_tracker",
    "plan_doc",
    "review",
    "review_waiver",
    "slice_id",
    "read_set",
    "write_set",
    "max_model_calls",
    "max_context_tokens",
    "max_cost_usd",
    "checkpoint_every_calls",
    "untracked_reason",
)

# Who reads this lane's diff before it lands. Declared at dispatch, because it
# is a property of the spec -- not a judgment the integrator makes at landing
# time with the work already in front of it and an incentive to wave it through.
REVIEW_MODES = ("integrator", "in-brief", "none")

# Values that look like compliance but carry no information. Rejecting these is
# the difference between enforcement and ritual: a required field answered
# "unknown" is an omission wearing a costume.
PLACEHOLDERS = {
    "", "-", "n/a", "na", "none yet", "tbd", "todo", "unknown", "unspecified",
    "?", "???", "xxx", "fixme", "placeholder",
}

STATUSES = ("pending", "running", "harvested")

# Limits are intentionally resolved at admission, then stored on the entry.
# A policy change must never silently change the budget of a running lane.
LANE_LIMIT_DEFAULTS = {
    "implementer": (40, 150_000, 8.00, 20),
    "reviewer": (25, 120_000, 4.00, 12),
    "verifier": (20, 100_000, 2.00, 10),
    "verifier-low-risk": (12, 80_000, 1.00, 8),
    "doc-writer": (16, 80_000, 1.00, 8),
    "inventory": (12, 80_000, 1.00, 8),
    "integrator": (25, 120_000, 4.00, 12),
    "analyst": (25, 120_000, 4.00, 12),
}

# Session modes that stop a worker to ask a human. `default` deserves naming
# precisely, because everything about it misleads: the id reads like "whatever
# the sensible default is", the label it actually carries is **Always Ask**, and
# it is what a Paseo spawn gets when `settings.modeId` is OMITTED -- even though
# the provider advertises `defaultMode: auto`. Verified on a live stalled
# worker: created with no mode, came up `currentModeId: "default"`, halted on
# its first tool call. A worker has no human watching its session, so Always Ask
# is not caution there; it is a deadlock that looks like a hang.
BLOCKING_MODES = {"default", "plan", "ask"}

# What a worker should launch with instead. `auto` runs a classifier over
# permission prompts rather than skipping them -- the moderate tier, and already
# what orchestrators chose in 145 of 164 recorded spawns, so this makes the
# common choice the automatic one. `bypassPermissions` never prompts and is the
# unattended answer, but it is a real security decision: set it per dispatch,
# deliberately, never as a default.
WORKER_MODE_DEFAULT = os.environ.get("ORCH_WORKER_MODE") or "auto"

# Model rungs, cheapest first. Relative to the provider and never absolute
# names, for the reason `delegation.md` gives: a table of model names rots the
# moment a provider ships a release. The ordering is what makes "escalate" and
# "above economy" computable rather than a judgment call.
#
# `default` is retired as a rung name -- it never named a fixed point, only
# whatever the provider currently selects when nothing is specified, and what
# it selected drifted up a tier without the word changing. The slot above
# `economy` is `advanced`. `default` survives with exactly one meaning now: the
# observed, unset state of a worker that loaded in on the provider's own
# choice -- never a rung, never something `open` or `escalate` will accept.
MODEL_RUNGS = ("minimal", "economy", "advanced", "frontier")

# A rung value already written into a tracker before this rename may still
# carry the literal string "default", meaning the rung above economy. Reading
# it back must not crash, so `stored_rung_index`/`display_rung` translate it;
# fresh input never gets this leniency -- see `reject_default_rung`.
LEGACY_DEFAULT_RUNG = "advanced"

# The rung a dispatch gets when nothing says otherwise. It is `economy` and not
# `advanced` because the provider's own implicit choice is not a fixed point:
# it means whatever the provider currently selects, and what it selects moved
# up a tier. The catalog in `delegation.md` was derived from a program where
# every worker ran on the provider's implicit choice and 90% of tasks needed
# one round -- but that choice was a Sonnet-class model at the time and is an
# Opus-class one now, so the unchanged sentence quietly became a 2.5x
# instruction. Measured over four days on one machine: 6,509 Opus-class calls
# in lane worktrees cost $616 against $246 for the same tokens one rung down,
# which is 39% of the whole bill riding on a word whose meaning drifted.
WORKER_MODEL_DEFAULT = os.environ.get("ORCH_WORKER_MODEL") or "economy"

# Above this needs a reason recorded. Splitting "flag" from "refuse" is
# deliberate: `advanced` is a defensible everyday choice that should still be
# visible on the roster, whereas `frontier` is escalation-only by policy, so it
# is the one rung `open` will not accept silently.
MODEL_FLAG_ABOVE = "economy"
MODEL_REFUSE_WITHOUT_REASON = {"frontier"}

# Effort, relative to the catalogue policy baseline, cheapest first. A model
# may map these policy levels to concrete provider thinking-option ids; when it
# does, omitting the provider setting is not neutral because its default may be
# more expensive than the policy baseline.
EFFORT_LEVELS = ("lowest", "one-below-default", "default", "above-default")

# What an escalation is about. A `task` escalation is a property of the work
# (it really spans subsystems) and carries to a fresh lane opened from the same
# brief; an `attempt` escalation answers one weak pass and does not -- a fresh
# agent restarts at the archetype's rung.
ESCALATION_SCOPES = ("task", "attempt")

# Follow-up prompts to one lane before the spawn guard advises a fresh agent.
# Each follow-up re-reads the lane's whole history; by the sixth round of one
# measured fix lane most of every call was earlier rounds' context.
LANE_ROUNDS_MAX = int(os.environ.get("ORCH_LANE_ROUNDS_MAX", 3))

# Labels `open` prints for the spawn, which is how the spawn guard ties a
# create_agent call to the entry whose rung it must honour.
LABEL_ENTRY, LABEL_TRACKER, LABEL_PROGRAM, LABEL_OVERRIDE = (
    "orch_entry", "orch_tracker", "orch_program", "orch_override")


def rung_index(rung: str) -> int:
    """Position in MODEL_RUNGS, or -1 for anything unrecognised.

    Strict: the legacy "default" spelling is unrecognised here, on purpose --
    this is the function fresh input is checked against. Reading a tracker
    already on disk goes through `stored_rung_index` instead.
    """
    try:
        return MODEL_RUNGS.index((rung or "").strip().lower())
    except ValueError:
        return -1


def stored_rung_index(rung: str) -> int:
    """Position for a rung value already recorded in a tracker.

    Unlike `rung_index`, this accepts the retired "default" spelling as
    `LEGACY_DEFAULT_RUNG`, because entries written before the rename hold it
    and must still compare correctly against a fresh rung -- e.g. `escalate`
    deciding whether a target actually raises the current one.
    """
    value = (rung or "").strip().lower()
    if value == "default":
        value = LEGACY_DEFAULT_RUNG
    try:
        return MODEL_RUNGS.index(value)
    except ValueError:
        return -1


def display_rung(rung: str) -> str:
    """Human label for a stored rung value, marking the legacy spelling."""
    value = (rung or "").strip().lower()
    if value == "default":
        return '%s (legacy "default")' % LEGACY_DEFAULT_RUNG
    return value


def reject_default_rung(value: str, label: str) -> None:
    """Refuse the retired "default" spelling on fresh input, with the hint.

    Called from every place a rung arrives from outside a tracker file: brief
    front matter, `--model`, `--to`. A tracker entry already on disk goes
    through `stored_rung_index`/`display_rung` instead -- it is read, not
    rejected.
    """
    if (value or "").strip().lower() == "default":
        raise OrchError(
            "%s: 'default' is not a rung -- it names whatever model a worker "
            "happens to load in with, the provider's own implicit choice, "
            "never a dispatch decision. Did you mean 'advanced' (the rung "
            "above economy)?" % label)

# An unfilled template slot -- `<one line, imperative>` -- is the likeliest form
# of copy-the-template-without-reading-it, so it is rejected as a placeholder.
UNFILLED_SLOT = re.compile(r"^<.+>$")


def is_placeholder(value: Any) -> bool:
    text = str(value).strip()
    return text.lower() in PLACEHOLDERS or bool(UNFILLED_SLOT.match(text))


# --------------------------------------------------------------------------- #
# errors
# --------------------------------------------------------------------------- #

class OrchError(Exception):
    """A user-facing failure. Printed without a traceback."""


# --------------------------------------------------------------------------- #
# identity: repo key, state root, program discovery
# --------------------------------------------------------------------------- #

# Matches the `track` call in `_track_counts`: five seconds is far past any
# healthy `rev-parse`, and well short of a human noticing a missing status line.
GIT_TIMEOUT_S = int(os.environ.get("ORCH_GIT_TIMEOUT", 5))


def _git(args: List[str], cwd: str) -> str:
    # Bounded, like every other subprocess here, and for a sharper reason: this
    # is the hottest one. `repo_identity` calls it on every `orch statusline`,
    # which the harness runs after every assistant message. An unbounded wait
    # for a git that is blocked on `index.lock` -- ordinary where a dozen linked
    # worktrees share one common git dir -- wedges the render, and the next
    # message starts another, so slow renders overlap instead of queueing.
    try:
        out = subprocess.run(
            ["git"] + args, cwd=cwd, check=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=GIT_TIMEOUT_S,
        )
    except FileNotFoundError:
        raise OrchError("git not found on PATH")
    except subprocess.TimeoutExpired:
        raise OrchError("git %s took over %ss in %s -- something is holding a "
                        "lock in the common git dir"
                        % (" ".join(args), GIT_TIMEOUT_S, cwd))
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode("utf-8", "replace").strip()
        raise OrchError("not a git repository (%s): %s" % (cwd, detail))
    return out.stdout.decode("utf-8", "replace").strip()


# Any of these changes what git would answer, so the filesystem fast path
# steps aside for git itself whenever one is set.
_GIT_ENV_OVERRIDES = ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE",
                      "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM")


def _read_first_line(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.readline().strip()
    except OSError:
        return None


def _fs_git_dirs(start: str) -> Optional[Tuple[str, str]]:
    """(per-worktree git dir, common git dir), answered from the filesystem.

    `statusline` runs this after every assistant message, and a git process
    costs ~60ms where these few reads cost well under one. Handles a plain
    checkout and a linked worktree (`.git` file -> gitdir -> `commondir`);
    returns None for anything else -- a start inside a git dir, an override
    in the environment, a layout that does not check out -- so the caller
    asks git, which stays the authority.
    """
    if any(os.environ.get(name) for name in _GIT_ENV_OVERRIDES):
        return None
    here = os.path.realpath(start)
    if not os.path.isdir(here):
        here = os.path.dirname(here)
    if ".git" in here.split(os.sep):
        return None
    while True:
        dot_git = os.path.join(here, ".git")
        if os.path.isdir(dot_git):
            git_dir = dot_git
            break
        if os.path.isfile(dot_git):
            line = _read_first_line(dot_git) or ""
            if not line.startswith("gitdir:"):
                return None
            git_dir = os.path.join(here, line[len("gitdir:"):].strip())
            break
        parent = os.path.dirname(here)
        if parent == here:
            return None
        here = parent
    if not os.path.isfile(os.path.join(git_dir, "HEAD")):
        return None
    common = git_dir
    pointer = _read_first_line(os.path.join(git_dir, "commondir"))
    if pointer:
        common = os.path.join(git_dir, pointer)
    if not os.path.isdir(common):
        return None
    return os.path.realpath(git_dir), os.path.realpath(common)


def _fs_common_dir(start: str) -> Optional[str]:
    """`git rev-parse --git-common-dir`, answered from the filesystem."""
    dirs = _fs_git_dirs(start)
    return dirs[1] if dirs else None


HOME_MARKER = "orch-home.json"
HOME_MARKER_VERSION = 1

# repo_key -> program, for keys resolved through a home marker in this process.
# Read by `resolve_program`, so a lane bound to P lands in the marker's program
# rather than being asked to choose between P's programs.
_MARKER_PROGRAM: Dict[str, str] = {}


def repo_identity(start: str) -> Tuple[str, str, str]:
    """Return (repo_key, repo_root, git_common_dir) of the program HOME.

    Keyed on the *common* git dir so every linked worktree of one repository
    maps to a single key. That is what lets the tracker outlive any individual
    lane worktree, and what keeps an orchestrator that moves between worktrees
    pointed at the same state.

    The home is, first match wins: `ORCH_HOME` (a path inside the planning
    repo), then a home marker in `start`'s own per-worktree git dir (written by
    `orch open` for a cross-repo lane), then `start`'s own repository. A lane
    bound to P therefore resolves exactly as a linked worktree of P does.
    """
    override = os.environ.get("ORCH_HOME")
    if override:
        key, root, common, _ = _local_identity(os.path.realpath(override))
        _MARKER_PROGRAM.pop(key, None)
        return key, root, common
    key, root, common, git_dir = _local_identity(os.path.realpath(start))
    marker = read_home_marker(git_dir)
    if marker:
        _MARKER_PROGRAM[marker["repo_key"]] = marker["program"]
        return marker["repo_key"], marker["root"], marker["common"]
    _MARKER_PROGRAM.pop(key, None)
    return key, root, common


def local_identity(start: str) -> Tuple[str, str, str, str]:
    """(repo_key, root, common, git_dir) of `start`'s OWN repository.

    Ignores `ORCH_HOME` and any home marker: this is what `open` compares a
    lane's worktree against, and where the marker for that worktree lives.
    """
    return _local_identity(os.path.realpath(start))


def read_home_marker(git_dir: str) -> Optional[Dict[str, Any]]:
    """The home marker in a per-worktree git dir, or None. Filesystem only."""
    try:
        with open(os.path.join(git_dir, HOME_MARKER), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != HOME_MARKER_VERSION:
        return None
    if not all(isinstance(data.get(k), str) and data.get(k)
               for k in ("repo_key", "root", "common", "program", "entry")):
        return None
    return data


@functools.lru_cache(maxsize=64)
def _local_identity(start: str) -> Tuple[str, str, str, str]:
    # Cached per process: a directory does not change repository mid-run, and
    # one command can ask several times (`open` asks three). The home marker is
    # deliberately NOT cached -- `close` removes it mid-run.
    dirs = _fs_git_dirs(start)
    if dirs is None:
        common = os.path.realpath(
            _git(["rev-parse", "--path-format=absolute", "--git-common-dir"], start))
        git_dir = os.path.realpath(_git(["rev-parse", "--absolute-git-dir"], start))
    else:
        git_dir, common = dirs
    root = os.path.realpath(os.path.dirname(common)) if common.endswith(".git") \
        else os.path.realpath(_git(["rev-parse", "--show-toplevel"], start))
    digest = hashlib.sha256(common.encode("utf-8")).hexdigest()[:8]
    return "%s-%s" % (os.path.basename(root), digest), root, common, git_dir


def state_root() -> str:
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "state"
    )
    return os.path.join(base, "agent-orchestration")


def program_dir(repo_key: str, program: str) -> str:
    return os.path.join(state_root(), repo_key, program)


def claude_settings_path() -> str:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(
        os.path.expanduser("~"), ".claude")
    return os.path.join(base, "settings.json")


def read_dirs() -> List[str]:
    """Every directory a worker is told to read but cannot reach unprompted.

    Two of them, failing for one reason: a read outside the working directory
    prompts. The state root holds the briefs. The skill's own directory holds
    the references a brief points at -- observed stalling a worker on
    `references/substrates/_capabilities.md` just as another stalled on a brief.

    Both spellings of each are returned, because a rule written for one does not
    match a read of the other and an older install may be a symlink into a
    checkout; `scripts/link-skills.sh` now installs copies.

    The skill directory is taken from where the skill is *installed*, not from
    where this file happens to be running. `scripts/link-skills.sh` copies into
    `~/.claude/skills` and `~/.agents/skills`, and those are the copies a worker
    reads; deriving it from `__file__` instead would write a permanent rule for
    whichever throwaway worktree the orchestrator was in at the time.
    """
    installed = [os.path.join(os.path.expanduser("~"), base, "skills",
                              "orchestrating")
                 for base in (".claude", ".agents")]
    skills = [d for d in installed if os.path.exists(d)]
    if not skills:      # not installed; the running copy is the only one there is
        skills = [os.path.dirname(os.path.dirname(os.path.abspath(__file__)))]

    out: List[str] = []
    for path in [state_root()] + skills:
        for spelling in (path, os.path.realpath(path)):
            spelling = os.path.normpath(spelling).rstrip("/")
            if spelling and spelling != "/" and spelling not in out:
                out.append(spelling)
    return out


def read_rule(directory: str) -> str:
    return "Read(//%s/**)" % directory.lstrip("/")


def missing_read_rules() -> List[str]:
    """The rules a worker needs that the human's settings do not yet grant.

    A *broader* existing rule counts: someone who has allowed `//Users/**` has
    already made this decision, and asking again would be noise.
    """
    settings = _load_json(claude_settings_path())
    allow = (settings.get("permissions") or {}).get("allow") or []
    prefixes = []
    for rule in allow:
        if not isinstance(rule, str) or not rule.startswith("Read("):
            continue
        pattern = rule[len("Read("):].rstrip(")").strip()
        if not pattern.startswith("//"):
            continue            # relative to a project, so not one of these
        prefix = "/" + pattern[2:].split("*", 1)[0].rstrip("/")
        if prefix != "/":
            prefixes.append(prefix)
    return [read_rule(d) for d in read_dirs()
            if not any(d == p or d.startswith(p + "/") for p in prefixes)]


def list_programs(repo_key: str) -> List[Dict[str, Any]]:
    root = os.path.join(state_root(), repo_key)
    if not os.path.isdir(root):
        return []
    found = []
    for name in sorted(os.listdir(root)):
        pdir = os.path.join(root, name)
        if not os.path.isdir(pdir):
            continue
        # Tracker-shaped names only -- the third site where globbing `*.json`
        # counted sidecars as trackers. Here it did not raise, it just lied
        # quietly: a program with one tracker and seven sidecars reported
        # trackers=8, and `updated` came from whichever sidecar was touched
        # last, so a program whose only recent activity was a cost advisory
        # writing its warn marker looked freshly dispatched.
        names = tracker_names(pdir)
        open_entries = 0
        newest = 0.0
        for tname in names:
            path = os.path.join(pdir, tname + ".json")
            newest = max(newest, os.path.getmtime(path))
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    open_entries += len(json.load(fh).get("entries", []))
            except (OSError, ValueError):
                pass
        found.append({
            "program": name,
            "path": pdir,
            "trackers": len(names),
            "open_entries": open_entries,
            "updated": datetime.fromtimestamp(newest, timezone.utc).isoformat(
                timespec="seconds") if newest else None,
        })
    return found


def resolve_program(repo_key: str, requested: Optional[str],
                    start: str = ".") -> str:
    """Pick the program, or explain why the caller must choose.

    Deliberately refuses to guess when several programs exist. A second
    namespace opened alongside an existing one splits state into halves that
    each look internally consistent -- the one minting mistake worth an
    interruption.

    The worktree's inbox claim is not a guess: it is a record, made on purpose,
    of which program this worktree belongs to. Without consulting it, every
    hook in a repo with two programs resolved nothing and exited silently --
    measured, an orchestrator ran to 642K with its context advisory never once
    able to fire.
    """
    if requested:
        return requested
    if _MARKER_PROGRAM.get(repo_key):
        return _MARKER_PROGRAM[repo_key]
    programs = list_programs(repo_key)
    if not programs:
        return "default"
    if len(programs) == 1:
        return programs[0]["program"]
    claimed = _claimed_program(repo_key, start)
    if claimed and claimed in {p["program"] for p in programs}:
        return claimed
    names = ", ".join(p["program"] for p in programs)
    raise OrchError(
        "several programs exist for this repo (%s); pass --program to choose.\n"
        "Do NOT mint a new one to avoid choosing: that splits your state." % names
    )


# --------------------------------------------------------------------------- #
# tracker file I/O
# --------------------------------------------------------------------------- #

# A parent-minted tracker id: `root`, `root.1`, `root.1.2`. Also the filter for
# scanning a program directory, which holds this program's other state files too
# (budget, transcripts, caches) -- reading one of those as a tracker used to
# abort a recursive read, and an aborted read looks exactly like an empty roster.
TRACKER_ID = re.compile(r"root(\.\d+)*")


def check_tracker_id(tracker_id: str) -> None:
    if not TRACKER_ID.fullmatch(tracker_id):
        raise OrchError(
            "tracker id %r is not parent-minted form (root, root.1, root.1.2)."
            % tracker_id
        )


def tracker_path(repo_key: str, program: str, tracker_id: str) -> str:
    check_tracker_id(tracker_id)
    return os.path.join(program_dir(repo_key, program), tracker_id + ".json")


def load_tracker(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        raise OrchError(
            "no tracker at %s.\nRun `orch open` to mint one, or `orch programs` "
            "to see what exists." % path
        )
    except ValueError as exc:
        raise OrchError("tracker at %s is not valid JSON: %s" % (path, exc))
    if data.get("version") != SCHEMA_VERSION:
        raise OrchError(
            "tracker at %s has schema version %r, expected %d"
            % (path, data.get("version"), SCHEMA_VERSION)
        )
    return data


def save_tracker(path: str, data: Dict[str, Any]) -> None:
    """Atomic whole-file replace.

    Safe without locking only because each tracker file has exactly one writer.
    If that ever stops being true, this is the function that breaks first -- and
    the fix is to restore single-writer scoping, not to add a lock.
    """
    data["updated_at"] = _now()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def new_tracker(tracker_id: str, program: str, repo_key: str, repo_root: str,
                common_dir: str, plan_doc: Optional[str],
                parent: Optional[str]) -> Dict[str, Any]:
    return {
        "version": SCHEMA_VERSION,
        "tracker_id": tracker_id,
        "parent_tracker": parent,
        "program": program,
        "repo_key": repo_key,
        "repo_path": repo_root,
        "git_common_dir": common_dir,
        "plan_doc": plan_doc,
        "created_at": _now(),
        "updated_at": _now(),
        "next_child_ordinal": 1,
        "next_entry": 1,
        "entries": [],
    }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# brief front matter
# --------------------------------------------------------------------------- #

def parse_front_matter(path: str) -> Dict[str, Any]:
    """Parse a brief's `---` delimited front matter.

    A deliberately small subset -- scalars, `- item` blocks, and inline
    `[a, b]` -- with hard failure on anything else. A lenient parser here would
    silently accept a malformed required field, which is the one thing this
    script exists to prevent.
    """
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError as exc:
        raise OrchError("cannot read brief %s: %s" % (path, exc))

    match = re.match(r"^---\r?\n(.*?)\r?\n---\s*(\r?\n|$)", text, re.DOTALL)
    if not match:
        raise OrchError(
            "brief %s has no `---` front matter block at the top of the file.\n"
            "The front matter is what supplies the tracker's required fields."
            % path
        )

    out: Dict[str, Any] = {}
    key = None
    for lineno, raw in enumerate(match.group(1).splitlines(), start=2):
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.lstrip().startswith("- "):
            if key is None:
                raise OrchError("%s:%d list item before any key" % (path, lineno))
            out.setdefault(key, [])
            if not isinstance(out[key], list):
                raise OrchError(
                    "%s:%d cannot mix a scalar and a list for %r"
                    % (path, lineno, key)
                )
            item = line.lstrip()[2:].strip()
            pair = _MAPPING_ITEM.match(item) if key in MAPPING_LIST_FIELDS else None
            out[key].append({pair.group(1): _scalar((pair.group(2) or "").strip())}
                            if pair else _scalar(item))
            continue
        # An indented `key: value` continues the mapping item above it.
        if (line[:1].isspace() and key in MAPPING_LIST_FIELDS
                and isinstance(out.get(key), list) and out[key]
                and isinstance(out[key][-1], dict)):
            pair = _MAPPING_ITEM.match(line.strip())
            if not pair:
                raise OrchError("%s:%d cannot parse %r as a mapping key"
                                % (path, lineno, line))
            out[key][-1][pair.group(1)] = _scalar((pair.group(2) or "").strip())
            continue
        if ":" not in line:
            raise OrchError(
                "%s:%d cannot parse %r (expected `key: value` or `- item`)"
                % (path, lineno, line)
            )
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if not value:
            out[key] = []          # a `- item` block is expected to follow
        elif value.startswith("[") and value.endswith("]"):
            inner = value[1:-1].strip()
            out[key] = [_scalar(p.strip()) for p in inner.split(",") if p.strip()]
        else:
            out[key] = _scalar(value)
    return out


# List fields whose items may be one-level mappings (`- track: T-1` plus
# indented `expect: ...` lines). Only these, so a colon inside an ordinary
# list item -- an artifact path, a note -- still reads as a plain string.
MAPPING_LIST_FIELDS = ("advances",)
_MAPPING_ITEM = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*):(?:\s+(.*)|)$")


ADVANCE_KEYS = ("track", "expect")


def advance_label(item: Any) -> str:
    """How one `advances` item prints: a plan id as-is, a mapping as track:<id>."""
    if isinstance(item, dict):
        return "track:%s" % item.get("track")
    return str(item)


def _scalar(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


TRACK_TIMEOUT_S = int(os.environ.get("ORCH_TRACK_TIMEOUT", 30))


def track_argv(sub: str, positionals: List[str], flags: List[str],
               root: str) -> List[str]:
    """argv for `track`: every flag first, then a literal `--`, then positionals.

    Track ids and `--expect` labels come from brief files an agent wrote. track
    reads any argument starting `--` as a flag and lets a later flag overwrite
    an earlier one, so an id such as `--allow-complete` would be taken as one.
    A bare `--` ends track's flag parsing; putting every flag of ours before it
    and every untrusted value after it means no value can be read as a flag.
    """
    return (["track", sub, "--json", "--cwd", root] + flags
            + ["--"] + positionals)


def run_track(sub: str, positionals: List[str], root: str,
              flags: Optional[List[str]] = None) -> Tuple[bool, Dict[str, Any]]:
    """`track <sub> --json --cwd <root> <flags> -- <positionals>` -> (ok, JSON).

    `flags` are ours (a flag and its value are separate elements); `positionals`
    are untrusted ids. On failure the parsed JSON is track's own error object
    (`error` code and `message`), or a synthesised one when it printed nothing
    parseable.
    """
    for value in positionals + [flags[i + 1] for i, f in enumerate(flags or [])
                                if f == "--expect" and i + 1 < len(flags)]:
        if value.startswith("-"):
            raise OrchError("refusing to pass %r to track: ids and labels must "
                            "not start with `-`." % value)
    args = [sub] + positionals
    try:
        out = subprocess.run(track_argv(sub, positionals, flags or [], root),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             timeout=TRACK_TIMEOUT_S)
    except FileNotFoundError:
        raise OrchError("`track` is not on PATH, and this brief names agent-track "
                        "targets. Install agent-track, or list the targets as plan "
                        "ids, which have no automated effect.")
    except subprocess.TimeoutExpired:
        return False, {"error": "TIMEOUT", "message": "track %s took over %ss"
                       % (" ".join(args), TRACK_TIMEOUT_S)}
    stream = out.stdout if out.returncode == 0 else (out.stderr or out.stdout)
    try:
        data = json.loads(stream.decode("utf-8", "replace") or "null")
    except ValueError:
        data = None
    if out.returncode == 0 and isinstance(data, dict):
        return True, data
    if isinstance(data, dict) and data.get("error"):
        return False, data
    return False, {"error": "TRACK_FAILED", "message": (
        out.stderr or out.stdout).decode("utf-8", "replace").strip()[:300]}


def track_targets(advances: Any) -> List[Dict[str, str]]:
    if not isinstance(advances, list):
        return []
    return [a for a in advances if isinstance(a, dict)]


def expect_task_state(item: Dict[str, Any], expect: str) -> Optional[str]:
    """'done', 'current' or 'open' for the task labelled `expect`; None if absent.

    Field names are track's own `show --json`: `tasks[].label`, `tasks[].checked`
    and `currentTask.label`.
    """
    matches = [t for t in item.get("tasks") or [] if t.get("label") == expect]
    if not matches:
        return None
    if all(t.get("checked") for t in matches):
        return "done"
    current = item.get("currentTask") or {}
    return "current" if current.get("label") == expect else "open"


def check_track_targets(advances: Any, root: str, path: str) -> None:
    """Refuse a brief whose agent-track target cannot be advanced by this lane."""
    for target in track_targets(advances):
        ok, item = run_track("show", [target["track"]], root)
        if not ok:
            raise OrchError("brief %s: track item %s: %s %s"
                            % (path, target["track"], item.get("error"),
                               item.get("message") or ""))
        state = expect_task_state(item, target["expect"])
        if state is None:
            raise OrchError(
                "brief %s: track item %s has no task labelled exactly %r. Its "
                "tasks: %s" % (path, target["track"], target["expect"],
                               "; ".join(t.get("label", "?") for t in item.get("tasks") or [])
                               or "(none)"))
        if state == "done":
            raise OrchError("brief %s: track item %s task %r is already done -- "
                            "this lane cannot advance it."
                            % (path, target["track"], target["expect"]))


def validate_brief(fields: Dict[str, Any], path: str) -> None:
    missing = [f for f in REQUIRED_BRIEF_FIELDS if f not in fields]
    if missing:
        raise OrchError(
            "brief %s is missing required front matter: %s\n"
            "See assets/BRIEF.template.md." % (path, ", ".join(missing))
        )

    for field in ("title", "worktree", "consumption"):
        value = fields[field]
        if isinstance(value, list):
            raise OrchError("brief %s: %s must be a single value" % (path, field))
        if is_placeholder(value):
            raise OrchError(
                "brief %s: %s is a placeholder (%r).\n"
                "A required field answered with a placeholder is an omission, "
                "and the tracker cannot use it." % (path, field, value)
            )

    artifacts = fields["expected_artifacts"]
    if not isinstance(artifacts, list) or not artifacts:
        raise OrchError(
            "brief %s: expected_artifacts must be a non-empty list.\n"
            "It is what tells a fresh orchestrator which uncommitted files are "
            "legitimately this worker's." % path
        )
    for item in artifacts:
        if is_placeholder(item):
            raise OrchError(
                "brief %s: expected_artifacts contains a placeholder (%r)."
                % (path, item)
            )

    advances = fields["advances"]
    if isinstance(advances, str):
        if advances.strip().lower() != "none":
            raise OrchError(
                "brief %s: advances must be a list of plan-item ids, or the "
                "literal `none`. Got %r.\n"
                "An explicit `none` is a decision; a blank is an omission."
                % (path, advances)
            )
    elif not isinstance(advances, list) or not advances:
        raise OrchError(
            "brief %s: advances must be a non-empty list or the literal `none`."
            % path
        )
    else:
        for item in advances:
            if not isinstance(item, dict):
                continue
            unknown = sorted(set(item) - set(ADVANCE_KEYS))
            if unknown:
                raise OrchError(
                    "brief %s: advances item %r has unknown key%s %s; a mapping "
                    "takes exactly `track` and `expect`%s."
                    % (path, item, "s" if len(unknown) > 1 else "", ", ".join(unknown),
                       " (`op` is reserved, not yet accepted)" if "op" in unknown else ""))
            for key in ADVANCE_KEYS:
                if not item.get(key) or is_placeholder(item[key]):
                    raise OrchError(
                        "brief %s: advances item %r needs a real `%s`. `expect` is "
                        "the exact label of the track task this lane completes."
                        % (path, item, key))
                if str(item[key]).startswith("-"):
                    raise OrchError(
                        "brief %s: advances item %r: `%s` must not start with `-`; "
                        "track would read it as a flag." % (path, item, key))

    if "review" in fields:
        mode = str(fields["review"]).strip()
        if mode not in REVIEW_MODES:
            raise OrchError(
                "brief %s: review must be one of %s. Got %r.\n"
                "`in-brief` claims this lane's own spec requires an independent "
                "pass, and the integrator will refuse to land unless the report "
                "actually carries that pass's result." % (path, ", ".join(REVIEW_MODES), mode)
            )
        if mode == "none" and not str(fields.get("review_waiver", "")).strip():
            raise OrchError(
                "brief %s: review: none requires review_waiver: <why this needs "
                "no second reader>.\nAn unreviewed lane is a decision someone "
                "must be able to find later." % path
            )

    for field in ("read_set", "write_set"):
        if field in fields:
            value = fields[field]
            if not isinstance(value, list) or (field == "read_set" and not value):
                raise OrchError("brief %s: %s must be a%s path list."
                                % (path, field,
                                   " non-empty" if field == "read_set" else ""))
            if any(is_placeholder(item) for item in value):
                raise OrchError("brief %s: %s contains a placeholder." % (path, field))
    for field in ("max_model_calls", "max_context_tokens",
                  "checkpoint_every_calls"):
        if field in fields:
            try:
                if int(str(fields[field])) <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                raise OrchError("brief %s: %s must be a positive integer."
                                % (path, field))
    if "max_cost_usd" in fields:
        try:
            if float(str(fields["max_cost_usd"])) <= 0:
                raise ValueError
        except (TypeError, ValueError):
            raise OrchError("brief %s: max_cost_usd must be a positive number." % path)

    if "model" in fields:
        reject_default_rung(fields["model"], "brief %s: model" % path)
        if rung_index(fields["model"]) < 0:
            raise OrchError(
                "brief %s: model must be one of %s -- a RUNG, not a model name.\n"
                "Names are resolved against the provider's live model list at "
                "spawn time, because a name written into a brief is wrong the "
                "next time the provider ships." % (path, ", ".join(MODEL_RUNGS))
            )

    if "progress_artifact" in fields:
        if is_placeholder(fields["progress_artifact"]):
            raise OrchError(
                "brief %s: progress_artifact is a placeholder. Omit the field or "
                "name a real artifact -- resumption after an interrupt is "
                "computed from it." % path
            )


# --------------------------------------------------------------------------- #
# entry helpers
# --------------------------------------------------------------------------- #

def find_entry(data: Dict[str, Any], ref: str) -> Dict[str, Any]:
    for entry in data["entries"]:
        if entry["entry"] == ref or entry.get("agent_id") == ref:
            return entry
    known = ", ".join(e["entry"] for e in data["entries"]) or "(none open)"
    raise OrchError("no open entry %r in %s. Open entries: %s"
                    % (ref, data["tracker_id"], known))


def paseo_runtime_model(agent_id: Optional[str]) -> Optional[str]:
    """The model a Paseo agent is actually running, as its record reports it.

    `config.model` is what was asked for; `runtimeInfo.model` is what the
    harness started. They differ when Claude Code swaps a blocked model for
    the account default without telling anyone -- in stream-json mode the
    warning reaches no one. None when there is no record or it says nothing.
    """
    if not agent_id:
        return None
    home = os.environ.get("PASEO_HOME") or os.path.join(os.path.expanduser("~"), ".paseo")
    for path in glob.glob(os.path.join(home, "agents", "*", "%s.json" % agent_id)):
        model = ((_load_json(path).get("runtimeInfo") or {}).get("model"))
        if model:
            return canonical_spawn_model(model)[0] or model
    return None


def entry_flags(entry: Dict[str, Any]) -> List[str]:
    flags = []
    if entry["status"] == "pending" and not entry.get("agent_id"):
        flags.append("NO-AGENT-ID")
    if entry.get("pending_message"):
        flags.append("MSG-QUEUED")
    if entry.get("child_tracker"):
        flags.append("sub:" + entry["child_tracker"])
    brief = entry.get("brief_path")
    if brief and not os.path.exists(brief):
        flags.append("BRIEF-MISSING")
    # A worker in a blocking mode is not slow, it is waiting for someone who is
    # not coming. Flagged rather than hidden, because from the outside it looks
    # exactly like a long task -- which is why it went unnoticed for so long.
    if entry.get("mode") in BLOCKING_MODES:
        flags.append("ASK-MODE:" + entry["mode"])
    elif not entry.get("mode"):
        flags.append("NO-MODE")
    # Spend, unlike a stall, never announces itself: a lane on the top rung
    # looks identical to a lane on the cheapest one until the invoice arrives.
    # So the roster says it out loud, and says whether anyone justified it.
    rung = entry.get("model")
    # Above the archetype's own start where it is recorded; entries opened
    # before archetypes set the start fall back to "above economy".
    start = entry.get("start_rung") or MODEL_FLAG_ABOVE
    if not rung:
        flags.append("NO-MODEL")
    elif stored_rung_index(rung) > rung_index(start):
        # `TIER:frontier` beside `HIGH-TIER:advanced` read as though the lower
        # one were higher. The rung is the fact; whether anyone justified it is
        # the suffix. A legacy "default" entry renders with its translation
        # named, so it never reads as the retired rung.
        flags.append("TIER:" + display_rung(rung) +
                     ("" if entry.get("model_reason") else ":NO-REASON"))
    # What was spawned against what was decided. The session this guards
    # decided nothing and spawned the provider default, which happened to sit
    # on the rung it would have chosen -- so nothing ever looked wrong.
    spawned = entry.get("spawned_model")
    if spawned and entry.get("resolved_models") and spawned not in entry["resolved_models"]:
        flags.append("TIER-MISMATCH:" + spawned)
    # The spawn record holds what was requested; only the harness knows what
    # it started. A Sonnet lane silently running Opus passes the check above.
    running = paseo_runtime_model(entry.get("agent_id")) if entry.get("resolved_models") else None
    if running and running not in entry["resolved_models"]:
        flags.append("RUNTIME-MISMATCH:" + running)
    if (entry.get("start_effort") and
            effort_index(entry.get("effort")) > effort_index(entry["start_effort"])):
        flags.append("EFFORT:" + str(entry["effort"]))
    if entry.get("long_context"):
        flags.append("LONG-CTX")
    if entry.get("same_family_ok"):
        flags.append("SAME-FAMILY")
    if entry.get("spawn_override"):
        flags.append("SPAWN-OVERRIDE")
    if int(entry.get("prompts_sent") or 0) > LANE_ROUNDS_MAX:
        flags.append("ROUNDS:%d" % entry["prompts_sent"])
    return flags


def entry_summary(entry: Dict[str, Any], status: Optional[str] = None) -> str:
    flags = entry_flags(entry)
    limits = entry.get("limits") or {}
    envelope = ("≤%sc/%sK/$%.2f" % (
        limits.get("max_model_calls", "?"),
        int(limits.get("max_context_tokens", 0) or 0) // 1000 or "?",
        float(limits.get("max_cost_usd", 0.0) or 0.0))
                if limits else "LEGACY-UNBOUNDED")
    return "  ".join(filter(None, [
        entry["entry"],
        status or entry["status"],
        (entry.get("agent_id") or "-")[:8],
        entry.get("session_name") or "-",
        entry["title"],
        envelope,
        ("[" + " ".join(flags) + "]") if flags else "",
    ]))


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #

def cmd_programs(args: argparse.Namespace) -> int:
    repo_key, root, _ = repo_identity(args.repo)
    programs = list_programs(repo_key)
    print("repo %s  (%s)" % (repo_key, root))
    if not programs:
        print("  no programs yet; `orch open` mints one")
        return 0
    for p in programs:
        print("  %-24s trackers=%d open=%d updated=%s"
              % (p["program"], p["trackers"], p["open_entries"], p["updated"]))
    return 0


def cmd_permissions(args: argparse.Namespace) -> int:
    """Check -- or grant -- the one read a brief-driven worker cannot start without.

    A brief lives in the orchestration state directory, which is deliberately
    outside every repository (`references/state.md` says why). That is right for
    the state and wrong for the reader: in Claude Code a read outside the working
    directory raises a permission prompt under every mode except
    `bypassPermissions`, so the first instruction in a brief-driven spawn is
    exactly the thing that stalls it. The skill's own reference corpus is
    outside the worktree for the same reason and stalls workers the same way.
    Choosing a better mode does not fix either -- only scope does. Four workers
    were found halted here at once: three on a brief, one on a reference.

    A rule per directory settles it for every worker, in every repository,
    permanently.
    """
    path = claude_settings_path()
    missing = missing_read_rules()

    if not missing:
        print("ok       briefs and references read without a prompt")
        for directory in read_dirs():
            print("         %s" % read_rule(directory))
        print("         via %s" % path)
        return 0

    if not args.install:
        print("MISSING  %d rule(s); a worker will stall on its first read"
              % len(missing))
        print("         a read outside the working directory prompts under every")
        print("         mode except bypass, and neither the briefs nor the")
        print("         skill's references are inside any worktree.")
        for rule in missing:
            print("         %s" % rule)
        print("         grant them once:  orch permissions --install")
        print("         or add to %s by hand under permissions.allow" % path)
        return 3

    # Never rewrite a settings file that did not parse. It is the human's own
    # configuration, it is not ours to reformat, and a file that fails to load is
    # far likelier to be mid-edit than to be empty.
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            raise OrchError(
                "%s did not parse (%s). Refusing to rewrite it -- add\n  %s\n"
                "to permissions.allow by hand."
                % (path, exc, "\n  ".join(missing)))
        if not isinstance(data, dict):
            raise OrchError("%s is not a JSON object. Refusing to rewrite it."
                            % path)
    else:
        data = {}

    perms = data.get("permissions")
    if not isinstance(perms, dict):
        perms = {}
    allow = perms.get("allow")
    if not isinstance(allow, list):
        allow = []
    for rule in missing:
        if rule not in allow:
            allow.append(rule)
    perms["allow"] = allow
    data["permissions"] = perms
    _save_json(path, data)

    for rule in missing:
        print("granted  %s" % rule)
    print("         in %s" % path)
    print("settings are read at launch, so this reaches the next worker spawned "
          "and not one already stalled. Answer that one's prompt by hand.",
          file=sys.stderr)
    return 0


def live_lane_count(repo_key: str, program: str) -> int:
    """Entries still holding a lane open, across every tracker in the program.

    Anything not yet harvested counts: a `pending` entry recorded before its
    spawn is about to become a process, and one whose worker died but was never
    closed is exactly the bookkeeping a ceiling should make someone fix.
    """
    try:
        trackers = _read_all_trackers(repo_key, program, True, "root")
    except OrchError:
        # A program with no tracker yet has no lanes, and the first dispatch is
        # never the one to refuse.
        return 0
    return sum(1 for _, data in trackers
               for entry in data.get("entries", [])
               if (entry.get("status") or "pending") != "harvested")

def resolved_lane_limits(fields: Dict[str, Any], archetype: str) -> Dict[str, Any]:
    """Resolve a bounded lane contract once, at admission."""
    calls, context, cost, checkpoint = LANE_LIMIT_DEFAULTS.get(
        archetype, (25, 120_000, 4.00, 12))
    return {
        "max_model_calls": int(fields.get("max_model_calls") or calls),
        "max_context_tokens": int(fields.get("max_context_tokens") or context),
        "max_cost_usd": float(fields.get("max_cost_usd") or cost),
        "checkpoint_every_calls": int(fields.get("checkpoint_every_calls") or checkpoint),
        "slice_id": str(fields.get("slice_id") or "unsliced"),
        "read_set": list(fields.get("read_set") or []),
        "write_set": list(fields.get("write_set") or []),
    }


def program_budget_state(repo_key: str, program: str) -> Dict[str, float]:
    """Measured snapshots plus reservations for all still-open lanes."""
    measured = sum(float(s.get("cost", 0.0) or 0.0)
                   for s in load_cost_snapshots(repo_key, program).values())
    reserved = 0.0
    for _, tracker in _read_all_trackers(repo_key, program, True, "root"):
        for entry in tracker.get("entries", []):
            if (entry.get("status") or "pending") != "harvested":
                reserved += float((entry.get("limits") or {}).get("max_cost_usd", 0.0))
    return {"measured": measured, "reserved": reserved}


def cmd_open(args: argparse.Namespace) -> int:
    repo_key, root, common = repo_identity(args.repo)
    fields = parse_front_matter(args.brief)
    validate_brief(fields, args.brief)
    check_track_targets(fields["advances"], root, args.brief)

    # Decide the session mode HERE, before the spawn, and record it. Left to the
    # spawn call it is a field that can be forgotten, and forgetting it is not
    # neutral -- it selects Always Ask. Deciding it at dispatch means the mode is
    # something the tracker can be asked about afterwards.
    mode = str(args.mode or fields.get("mode") or WORKER_MODE_DEFAULT).strip()
    if mode in BLOCKING_MODES and not args.ask_mode_ok:
        raise OrchError(
            "mode %r stops the worker to ask a human, and nobody is watching a "
            "worker's session. It will halt on its first tool call -- usually "
            "the read of this very brief -- and present as a hang rather than "
            "as a question.\nSpawn with settings.modeId=%r instead. Pass "
            "--ask-mode-ok if this dispatch genuinely is meant to stop and "
            "wait." % (mode, WORKER_MODE_DEFAULT))

    # Same argument one dial over, and the archetype decides it. A rung left
    # to the spawn call is forgotten; a rung left to the brief is copied from
    # the last brief. Both happened: every lane in one program started at
    # `advanced` because the previous brief said so, with a reason written
    # after the choice. So the archetype's rung is the start and the ceiling,
    # and anything above it is an escalation made before dispatch -- with a
    # reason, a checkable pointer to the evidence, and a record in the log.
    archetype, policy = resolve_archetype(fields["archetype"])
    start_rung = policy["rung"]
    start_effort = policy["effort"]
    model = str(args.model or fields.get("model") or start_rung).strip().lower()
    reject_default_rung(model, "--model")
    if rung_index(model) < 0:
        raise OrchError("--model must be one of %s. Got %r."
                        % (", ".join(MODEL_RUNGS), model))
    effort = str(args.effort or fields.get("effort") or start_effort).strip().lower()
    if effort_index(effort) < 0:
        raise OrchError("effort must be one of %s, relative to the catalogue "
                        "policy baseline. Got %r." % (", ".join(EFFORT_LEVELS), effort))
    long_context = bool(args.long_context or str(fields.get("long_context", "")).strip().lower()
                        in ("true", "yes", "1"))
    model_reason = str(args.model_reason or fields.get("model_reason") or "").strip()
    if is_placeholder(model_reason) and model_reason:
        raise OrchError("--model-reason is a placeholder (%r)." % model_reason)

    brief_abs = os.path.abspath(args.brief)
    raised = []
    if rung_index(model) > rung_index(start_rung):
        raised.append(("to", model, rung_index, "rung %s above %s's %s start"
                       % (model, archetype, start_rung)))
    if effort_index(effort) > effort_index(start_effort):
        raised.append(("effort", effort, effort_index, "effort %s above %s's %s"
                       % (effort, archetype, start_effort)))
    if long_context:
        raised.append(("long_context", True, lambda v: 1 if v else 0,
                       "a long-context variant"))
    evidence = None
    carried = []
    if raised:
        repo_key_early = repo_identity(args.repo)[0]
        program_early = args.program or (resolve_program(repo_key_early, None, args.repo)
                                         if list_programs(repo_key_early) else None)
        uncovered = []
        for field, wanted, order, what in raised:
            rec = (carried_escalation(repo_key_early, program_early, brief_abs,
                                      field, wanted, order) if program_early else None)
            if rec:
                carried.append(rec)
            else:
                uncovered.append(what)
        if uncovered:
            if not model_reason:
                raise OrchError(
                    "%s is an escalation, and this dispatch has not earned it "
                    "yet.\nStart at %s / %s effort and escalate on a signal -- "
                    "that costs one adjustment, and starting high costs every "
                    "dispatch. If the evidence is visible before dispatch, give "
                    "it: --model-reason \"<the signal>\" --evidence "
                    "field:<brief field>|entry:<id>|<path>. If you want a higher "
                    "start because the brief feels vague, fix the brief."
                    % ("; ".join(uncovered), start_rung, start_effort))
            evidence = check_evidence(args.evidence or fields.get("escalation_evidence"),
                                      fields, "--evidence")
        elif not model_reason:
            model_reason = "carried from %s: %s" % (
                ", ".join(sorted({r.get("entry", "?") for r in carried})),
                "; ".join(sorted({r.get("reason", "") for r in carried})))

    # Independence. A reviewer's model must come from a different lineage than
    # the authors of what it reviews -- two sizes of one lineage share its blind
    # spots -- so the authors are resolved here and excluded from the rung.
    position = archetype_position(archetype, policy)
    authors: List[str] = []
    same_family_ok = str(args.same_family_ok or fields.get("same_family_ok") or "").strip()
    if position != "primary":
        authors = resolve_authors(args, fields, waived=bool(same_family_ok))
        if not authors and not same_family_ok:
            raise OrchError(
                "%s needs the author's family, because its independence is the "
                "point: brief `author_family: <family>` or `reviews: <entry>`, or "
                "--author-family. If no other lineage is reachable, say so: "
                "--same-family-ok \"<why>\"." % archetype)
    exclude = [] if same_family_ok else authors
    availability = availability_for(args.repo)
    dropped_models = availability_warning(model, exclude, availability)
    resolved, position_notes = lane_models(
        model, position, authors, bool(same_family_ok), availability)
    if dropped_models:
        print("warning: %s rung excludes unavailable Claude candidates: %s"
              % (model, ", ".join(dropped_models)), file=sys.stderr)
    if not resolved:
        raise OrchError(
            "the %s rung has no usable candidate after lineage and local "
            "Claude availability policy. %s"
            % (model, ("Pass --same-family-ok \"<why>\" to review within it, "
                       "on the record." if exclude else
                       "Update local Claude/Paseo policy or choose another rung.")))
    thinking_options = resolved_thinking_options(resolved, effort)

    if args.program:
        program = args.program
    elif list_programs(repo_key):
        # Something already exists: reuse it, or refuse to guess between several.
        program = resolve_program(repo_key, None, args.repo)
    else:
        # First program for this repo. Derive from the plan document's directory
        # if there is one, else `default`. Notify, do not ask -- a poor name is
        # recoverable, and an interruption per program is not worth it.
        plan_doc = fields.get("plan_doc")
        derived = os.path.basename(os.path.dirname(str(plan_doc))) if plan_doc else ""
        program = derived or "default"

    # Planned work in an agent-track program names its item, or says why not.
    untracked_open = None
    level = policy_level(repo_key, program)
    if (level != "off" and not track_targets(fields["advances"])
            and uses_agent_track(root)):
        reason = fields.get("untracked_reason")
        reason = "" if reason is None or isinstance(reason, list) else str(reason).strip()
        if reason and not is_placeholder(reason):
            untracked_open = reason
        else:
            msg = ("brief %s names no agent-track target. Add a `track:` mapping "
                   "to `advances`, or set `untracked_reason: <why>` in its front "
                   "matter." % args.brief)
            if level == "strict":
                raise OrchError(msg)
            print("warning: %s" % msg, file=sys.stderr)

    # Counted across the whole program, not this tracker, because the resources
    # a lane consumes are machine-wide and a child tracker's lanes are just as
    # real as root's.
    if not args.over_fanout:
        live = live_lane_count(repo_key, program)
        if live >= FANOUT_MAX:
            raise OrchError(
                "%d lanes already live in program %r, and the ceiling is %d.\n"
                "Each live lane is a harness process, its MCP servers and a "
                "worktree, so the cost of the widest fan-out is paid by the "
                "machine rather than by this program's numbers.\nLand and "
                "`orch close` what is finished, then dispatch. Raise the "
                "ceiling with ORCH_FANOUT_MAX, or pass --over-fanout for this "
                "one dispatch if it genuinely cannot wait."
                % (live, program, FANOUT_MAX))

    limits = resolved_lane_limits(fields, archetype)
    budget = load_budget(repo_key, program)
    limit = float(budget.get("limit") or 0.0)
    if limit and not getattr(args, "over_budget", False):
        state = program_budget_state(repo_key, program)
        committed = state["measured"] + state["reserved"] + limits["max_cost_usd"]
        if committed > limit:
            raise OrchError(
                "budget admission refused: $%.2f measured + $%.2f reserved + "
                "$%.2f for this lane exceeds the $%.2f program limit. Harvest "
                "or close lanes, lower max_cost_usd, or pass --over-budget."
                % (state["measured"], state["reserved"], limits["max_cost_usd"], limit))

    tracker_id = args.tracker or fields.get("tracker_id") or "root"
    path = tracker_path(repo_key, program, tracker_id)

    if os.path.exists(path):
        data = load_tracker(path)
    else:
        data = new_tracker(
            tracker_id, program, repo_key, root, common,
            fields.get("plan_doc"), fields.get("parent_tracker"),
        )
        print("minted program %r tracker %r at %s"
              % (program, tracker_id, path), file=sys.stderr)

    entry_id = "e%d" % data["next_entry"]
    # A lane in another repository is bound to this program by a marker in its
    # own worktree's git dir. Refused here, before anything is saved.
    lane_git_dir = cross_repo_git_dir(fields["worktree"], repo_key)
    if lane_git_dir:
        check_home_marker(lane_git_dir, program, tracker_id, entry_id)
    data["next_entry"] += 1
    entry = {
        "entry": entry_id,
        "status": "pending",
        "title": fields["title"],
        "brief_path": os.path.abspath(args.brief),
        "worktree": fields["worktree"],
        # The substrate's own handle for whatever holds this lane -- a Paseo
        # workspace id, and nothing at all on a substrate with no such object.
        # Recorded here because a lane's container is invisible from the
        # tracker otherwise, and an unnamed container is one nobody reclaims.
        "workspace_id": args.workspace_id,
        "expected_artifacts": fields["expected_artifacts"],
        "advances": fields["advances"],
        "consumption": fields["consumption"],
        "progress_artifact": fields.get("progress_artifact"),
        "agent_id": args.agent_id,
        "session_name": None,
        "archetype": archetype,
        "review": fields.get("review", "integrator"),
        "review_waiver": fields.get("review_waiver"),
        "model": model,
        "model_reason": model_reason or None,
        "start_rung": start_rung,
        "effort": effort,
        "start_effort": start_effort,
        "long_context": long_context,
        "position": position,
        "author_lineages": authors,
        "exclude_lineages": exclude,
        "same_family_ok": same_family_ok or None,
        "resolved_models": [row["model"] for row in resolved],
        "resolved_thinking_options": thinking_options,
        "spawned_model": None,
        "prompts_sent": 0,
        "mode": mode,
        "child_tracker": None,
        "pending_message": None,
        "limits": limits,
        "opened_at": _now(),
        "updated_at": _now(),
        "notes": [],
    }
    if args.agent_id:
        entry["status"] = "running"
    data["entries"].append(entry)
    save_tracker(path, data)
    if untracked_open:
        append_override(repo_key, program, "untracked-open", tracker_id, entry_id,
                        [], untracked_open)
    if lane_git_dir:
        write_home_marker(lane_git_dir, {
            "version": HOME_MARKER_VERSION, "repo_key": repo_key, "root": root,
            "common": common, "program": program, "tracker": tracker_id,
            "entry": entry_id})
        print("bound %s to program %r (%s)" % (fields["worktree"], program,
                                                os.path.join(lane_git_dir, HOME_MARKER)),
              file=sys.stderr)
    if raised and evidence:
        append_escalation(repo_key, program, {
            "at": _now(), "entry": entry_id, "title": entry.get("title"),
            "archetype": archetype, "brief_path": brief_abs, "at_open": True,
            "scope": "task", "from": start_rung, "to": model,
            "effort_from": start_effort, "effort": effort,
            "long_context": long_context or None,
            "reason": model_reason, "evidence": evidence,
        })

    print(entry_id)
    labels = {LABEL_ENTRY: entry_id}
    if tracker_id != "root":
        labels[LABEL_TRACKER] = tracker_id
    if len(list_programs(repo_key)) > 1:
        labels[LABEL_PROGRAM] = program
    # Printed, never described: the failure this prevents is a forgotten field,
    # and a description can be read and still not copied. The rung is resolved
    # to exact models here because "the advanced rung of the provider's list"
    # was answered with the provider default, which happened to be advanced --
    # and on a provider whose default is cheap the same gap under-powers a lane.
    print("%s %s -> %s / %s effort%s -> spawn one of: %s%s"
          % (entry_id, archetype, model, effort,
             " (long context)" if long_context else "",
             ", ".join(row["model"] for row in resolved),
             " [excluding lineage %s]" % ", ".join(exclude) if exclude else ""),
          file=sys.stderr)
    print_notes(position_notes)
    if thinking_options:
        print("required thinkingOptionId by model: %s"
              % ", ".join("%s=%s" % pair for pair in sorted(thinking_options.items())),
              file=sys.stderr)
    unmapped = [row["model"] for row in resolved if row["model"] not in thinking_options]
    if unmapped:
        print_notes(["no effort mapping for %s: the host's own default applies"
                     % ", ".join(unmapped)])
    if _spend_module().pricing_module().detect_harness(None)["harness"] == "claude-code":
        hints = agent_spawn_hints(entry["resolved_models"])
        print("as a Claude Code subagent: %s, with the line `%s: %s` in its prompt%s"
              % ("; ".join(hints) if hints else
                 "no current alias or agent definition spawns these -- `spend agents --write` pins one",
                 LABEL_ENTRY, entry_id,
                 "" if tracker_id == "root" else " and `%s: %s`" % (LABEL_TRACKER, tracker_id)),
              file=sys.stderr)
    print("every lane prompt carries this line: %s" % LANE_LOAD_LINE, file=sys.stderr)
    flags = entry_flags(entry)
    if flags:
        print("flags: " + " ".join(flags), file=sys.stderr)
    if not args.agent_id:
        settings_hint = {"modeId": mode}
        if not unmapped and len(set(thinking_options.values())) == 1:
            settings_hint["thinkingOptionId"] = next(iter(thinking_options.values()))
        print("recorded before spawn. Spawn with provider <provider>/<one of the "
              "models above>, settings %s and labels %s -- the spawn guard "
              "refuses any other model, a missing mode (Always Ask halts the "
              "worker on its first tool call), and an unlabelled spawn while "
              "entries are pending. Then run:\n"
              "  orch update %s --agent-id <id> --session-name <name>%s"
              % (json.dumps(settings_hint), json.dumps(labels), entry_id,
                 "" if entry["workspace_id"] or not lane_has_own_tree(entry, args.repo)
                 else " --workspace-id <id>"),
              file=sys.stderr)
    if missing_read_rules():
        print("warning: this brief, and the skill references it points at, sit "
              "outside the worker's worktree and are not allow-listed, so the "
              "worker's first act -- reading them -- will prompt whatever mode "
              "it runs in. Settle it once for every future worker:\n"
              "  orch permissions --install", file=sys.stderr)
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    repo_key, _, _ = repo_identity(args.repo)
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    path = tracker_path(repo_key, program, args.tracker)
    data = load_tracker(path)
    entry = find_entry(data, args.entry)

    changed = []
    if args.agent_id:
        entry["agent_id"] = args.agent_id
        if entry["status"] == "pending":
            entry["status"] = "running"
        changed.append("agent_id")
    if args.session_name:
        entry["session_name"] = args.session_name
        changed.append("session_name")
    if getattr(args, "workspace_id", None):
        # Usually set here rather than at `open`: the container is minted at
        # spawn time, which is after the brief was written and recorded.
        entry["workspace_id"] = args.workspace_id.strip()
        changed.append("workspace_id")
    if args.status:
        if args.status not in STATUSES:
            raise OrchError("status must be one of %s" % ", ".join(STATUSES))
        entry["status"] = args.status
        changed.append("status")
    if args.mode:
        # No BLOCKING_MODES refusal here, deliberately. `update` is the repair
        # path: an agent already stalled in Always Ask has to be recorded as
        # such before it can be reported, and refusing the write would leave
        # the tracker describing a worker that does not exist.
        entry["mode"] = args.mode.strip()
        changed.append("mode")
    if getattr(args, "model", None):
        # Correcting the record, not escalating. Same reasoning as --mode above:
        # a worker that is actually on a different rung than the tracker says
        # has to be writable before anyone can report the discrepancy. Raising a
        # rung deliberately goes through `escalate`, which demands a reason and
        # keeps it.
        rung = args.model.strip().lower()
        reject_default_rung(rung, "--model")
        if rung_index(rung) < 0:
            raise OrchError("--model must be one of %s" % ", ".join(MODEL_RUNGS))
        entry["model"] = rung
        if entry.get("resolved_models") is not None:
            resolved, notes = entry_models(entry, rung, availability_for(args.repo))
            entry["resolved_models"] = [row["model"] for row in resolved]
            print_notes(notes)
            entry["resolved_thinking_options"] = resolved_thinking_options(
                [{"model": model_id} for model_id in entry["resolved_models"]],
                str(entry.get("effort") or "default"))
        changed.append("model")
    if getattr(args, "spawned_model", None):
        # The record the spawn guard writes itself under Claude Code. On a
        # harness with no PreToolUse hook this is the only way the roster can
        # compare what was spawned with what was decided.
        canonical, long_ctx = canonical_spawn_model(args.spawned_model)
        if canonical is None:
            raise OrchError(
                "--spawned-model %r does not resolve to a canonical id. Aliases "
                "are refused because what they name drifts; pass the provider's "
                "own id." % args.spawned_model)
        entry["spawned_model"] = canonical
        if long_ctx and not entry.get("long_context"):
            entry["notes"].append({"at": _now(), "note": "spawned long-context "
                                   "variant without a long-context escalation"})
        changed.append("spawned_model")
    if args.pending_message is not None:
        entry["pending_message"] = args.pending_message or None
        changed.append("pending_message")
    if args.note:
        entry["notes"].append({"at": _now(), "note": args.note})
        changed.append("note")

    if not changed:
        raise OrchError("nothing to update; pass at least one field")
    entry["updated_at"] = _now()
    save_tracker(path, data)
    print("%s updated: %s" % (entry["entry"], ", ".join(changed)))
    return 0


def cmd_mint_child(args: argparse.Namespace) -> int:
    """Allocate a child tracker id. The parent is the only minter, by design."""
    repo_key, _, _ = repo_identity(args.repo)
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    path = tracker_path(repo_key, program, args.tracker)
    data = load_tracker(path)
    entry = find_entry(data, args.entry)

    if entry.get("child_tracker"):
        print(entry["child_tracker"])
        return 0

    child = "%s.%d" % (data["tracker_id"], data["next_child_ordinal"])
    data["next_child_ordinal"] += 1
    entry["child_tracker"] = child
    entry["updated_at"] = _now()
    save_tracker(path, data)
    print(child)
    print("put `tracker_id: %s` in that worker's brief front matter; it must "
          "never mint its own." % child, file=sys.stderr)
    return 0


def _marker_names(marker: Dict[str, Any]) -> Tuple[Any, Any, Any]:
    return marker.get("program"), marker.get("tracker"), marker.get("entry")


def cross_repo_git_dir(worktree: Any, repo_key: str) -> Optional[str]:
    """The lane worktree's own git dir when it belongs to ANOTHER repository.

    None for a same-repo lane (today's behaviour, unchanged), including one
    whose worktree does not exist yet -- the substrate usually creates it after
    `open`. Refuses the two cross-repo shapes a marker cannot safely bind.
    """
    path = os.path.realpath(str(worktree))
    probe = path
    while not os.path.exists(probe) and os.path.dirname(probe) != probe:
        probe = os.path.dirname(probe)
    try:
        key, _, common, git_dir = local_identity(probe)
    except OrchError:
        return None             # not in any repository: nothing to bind
    if key == repo_key:
        return None
    if probe != path:
        raise OrchError(
            "worktree %s does not exist, and it sits inside another repository "
            "(%s). Cross-repo lanes need their linked worktree created before "
            "`orch open`, because the home marker is written into it." % (path, key))
    if git_dir == common:
        raise OrchError(
            "worktree %s is a primary checkout of %s. Cross-repo lanes need a "
            "linked worktree -- a marker in a primary checkout would bind every "
            "session in that repo. `git -C %s worktree add <path>` and point the "
            "brief at that." % (path, key, path))
    return git_dir


def check_home_marker(git_dir: str, program: str, tracker: str, entry: str) -> None:
    existing = read_home_marker(git_dir)
    if existing and _marker_names(existing) != (program, tracker, entry):
        raise OrchError(
            "this worktree is already bound to program %r tracker %r entry %r "
            "(%s). One lane per worktree: close that entry first, or use another "
            "worktree." % (existing.get("program"), existing.get("tracker"),
                           existing.get("entry"), os.path.join(git_dir, HOME_MARKER)))


def write_home_marker(git_dir: str, marker: Dict[str, Any]) -> None:
    """Atomic, and a no-op when the marker already says exactly this."""
    path = os.path.join(git_dir, HOME_MARKER)
    if read_home_marker(git_dir) == marker:
        return
    fd, tmp = tempfile.mkstemp(dir=git_dir, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(marker, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def remove_home_marker(entry: Dict[str, Any], program: str, tracker: str) -> Optional[str]:
    """Drop the lane worktree's home marker if it names this entry; its path if so."""
    worktree = entry.get("worktree")
    if not worktree or not os.path.isdir(str(worktree)):
        return None
    try:
        git_dir = local_identity(str(worktree))[3]
    except OrchError:
        return None
    marker = read_home_marker(git_dir)
    if not marker or _marker_names(marker) != (program, tracker, entry["entry"]):
        return None
    path = os.path.join(git_dir, HOME_MARKER)
    try:
        os.unlink(path)
    except FileNotFoundError:
        return None
    return path


def lane_has_own_tree(entry: Dict[str, Any], repo: Optional[str]) -> bool:
    """Whether this lane runs somewhere other than the orchestrator's own tree.

    A lane with its own tree has a container that something had to create, and
    therefore one that something has to reclaim; a lane sharing this agent's
    tree has none. Derived from the worktree rather than from the presence of a
    `workspace_id`, so that an absent id reads as an omission rather than as
    proof no container exists.
    """
    lane = entry.get("worktree")
    if not lane:
        return False
    try:
        return os.path.realpath(str(lane)) != _worktree_key(repo)
    except (OSError, ValueError, OrchError):
        return False


def reclaim_close_obligations(entry: Dict[str, Any], repo: Optional[str]) -> List[str]:
    """What closing this entry owes the container the lane ran in.

    Same argument as `wake_close_obligations`: the lane's container stops being
    useful the moment the lane closes, and close is the last moment an agent is
    reliably looking at this entry. Deferred to housekeeping it is deferred
    forever, and the cost is not only disk -- on a substrate that surfaces
    finished workers for review, every un-reclaimed lane is a row the human has
    to dismiss to find the one that actually wants them.

    Names the container and stops. Whether reclaiming it is one call or several
    is the substrate's business, not the tracker's.
    """
    workspace = entry.get("workspace_id")
    if workspace:
        return [
            "RECLAIM: %s held workspace %s. Archive it at the substrate NOW -- "
            "it takes the lane's agents, its terminals and its worktree "
            "directory with it, and a worker that is gone cannot sit in the "
            "human's review queue. Commit first: archiving a worktree keeps "
            "the branch and not the uncommitted tree."
            % (entry["entry"], workspace)
        ]

    # No container recorded. That is correct for a lane that ran in the
    # orchestrator's own tree, and a silent leak for one that did not.
    if lane_has_own_tree(entry, repo):
        return [
            "NOTE: %s ran in %s, which is not this agent's own tree, and no "
            "workspace id was recorded. If the substrate created that tree, it "
            "owns an object nobody is going to reclaim -- find it and archive "
            "it by hand. Record it at dispatch next time: `orch update <e> "
            "--workspace-id <id>`." % (entry["entry"], entry.get("worktree"))
        ]
    return []


def close_entry(repo_key: str, program: str, tracker: str, path: str,
                data: Dict[str, Any], entry: Dict[str, Any], consumed: str,
                repo: Optional[str]) -> None:
    """Remove a consumed entry and report what closing it owes. Shared by
    `orch close` and `orch consume`, so the two can never drift apart."""
    data["entries"] = [e for e in data["entries"] if e["entry"] != entry["entry"]]
    save_tracker(path, data)
    print("closed %s (%s): %s" % (entry["entry"], entry["title"], consumed))
    unbound = remove_home_marker(entry, program, tracker)
    if unbound:
        print("unbound %s" % unbound, file=sys.stderr)
    # A closed entry has nothing left to apply; an exception left behind would
    # be surfaced at every resume for an entry that no longer exists.
    exc = exception_path(repo_key, program, tracker, entry["entry"])
    if os.path.exists(exc):
        os.unlink(exc)

    # A lane's liveness insurance dies with the lane. Reported here because
    # closing is the last moment an agent is reliably looking at this entry --
    # deferred to "housekeeping", it is the thing that gets deferred forever.
    arm_wake_ticks(repo_key, program)
    for line in wake_close_obligations(repo_key, program, tracker,
                                       entry["entry"], len(data["entries"])):
        print(line, file=sys.stderr)
    for line in reclaim_close_obligations(entry, repo):
        print(line, file=sys.stderr)
    if entry.get("child_tracker"):
        child = tracker_path(repo_key, program, entry["child_tracker"])
        if os.path.exists(child):
            remaining = len(load_tracker(child).get("entries", []))
            if remaining:
                print("NOTE: sub-orchestrator %s still has %d open entr%s"
                      % (entry["child_tracker"], remaining,
                         "y" if remaining == 1 else "ies"), file=sys.stderr)


def cmd_close(args: argparse.Namespace) -> int:
    repo_key, _, _ = repo_identity(args.repo)
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    path = tracker_path(repo_key, program, args.tracker)
    data = load_tracker(path)
    entry = find_entry(data, args.entry)

    # A track-linked entry closes through `consume`, which advances the item.
    # Refused at every level: mapping `advances` are new, so nothing older is hit.
    targets = [str(t.get("track")) for t in track_targets(entry.get("advances"))]
    untracked = (args.untracked or "").strip()
    if targets and not untracked:
        eid = entry["entry"]
        raise OrchError(
            "%s has agent-track targets (%s). Close it with `orch consume %s "
            "--consumed ... --evidence ...`,\nor, if the item must not advance, "
            "`orch close %s --consumed \"...\" --untracked \"<why>\"`."
            % (eid, ", ".join(targets), eid, eid))
    if targets and is_placeholder(untracked):
        raise OrchError("--untracked is a placeholder (%r). Say why the track "
                        "item must not advance." % untracked)

    if not args.consumed or is_placeholder(args.consumed):
        raise OrchError(
            "closing requires --consumed '<what happened to the output>'.\n"
            "This entry's stated consumption was: %s\n"
            "An entry you cannot describe as consumed is one whose output "
            "nobody used -- that is the signal, not a formality."
            % entry["consumption"]
        )
    close_entry(repo_key, program, args.tracker, path, data, entry,
                args.consumed, args.repo)
    if targets:
        append_override(repo_key, program, "untracked-close", args.tracker,
                        entry["entry"], targets, untracked)
    return 0


# --------------------------------------------------------------------------- #
# consume: verify evidence, advance agent-track, close -- or leave an exception
# --------------------------------------------------------------------------- #

EXCEPTION_VERSION = 1


def exceptions_dir(repo_key: str, program: str) -> str:
    return os.path.join(program_dir(repo_key, program), "exceptions")


def exception_path(repo_key: str, program: str, tracker: str, entry: str) -> str:
    return os.path.join(exceptions_dir(repo_key, program), "%s.%s.json" % (tracker, entry))


def load_exceptions(repo_key: str, program: str) -> List[Dict[str, Any]]:
    edir = exceptions_dir(repo_key, program)
    if not os.path.isdir(edir):
        return []
    found = []
    for name in sorted(os.listdir(edir)):
        if name.endswith(".json"):
            rec = _load_json(os.path.join(edir, name))
            if rec:
                found.append(rec)
    return found


def _git_ok(args: List[str], cwd: str) -> bool:
    try:
        return subprocess.run(["git", "-C", cwd] + args, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL,
                              timeout=GIT_TIMEOUT_S).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def verify_evidence(item: str) -> Optional[str]:
    """None when the evidence item checks out, else why it does not."""
    if item.startswith("commit:"):
        repo_part, at, rest = item[len("commit:"):].rpartition("@")
        if not at or not repo_part or not rest:
            return "expected commit:<repo path>@<sha>[,on=<ref>]"
        sha, _, opt = rest.partition(",")
        ref = None
        if opt:
            if not opt.startswith("on=") or not opt[3:]:
                return "unknown commit option %r (only on=<ref>)" % opt
            ref = opt[3:]
        if not os.path.isabs(repo_part):
            return "repo path %r is relative; give an absolute path" % repo_part
        repo = os.path.realpath(repo_part)
        if not os.path.isdir(repo):
            return "repo %s does not exist" % repo
        if not _git_ok(["cat-file", "-e", "%s^{commit}" % sha], repo):
            return "%s is not a commit in %s" % (sha, repo)
        if ref and not _git_ok(["merge-base", "--is-ancestor", sha, ref], repo):
            return "%s is not on %s in %s" % (sha, ref, repo)
        return None
    if item.startswith("file:"):
        target = item[len("file:"):]
        if not os.path.isabs(target):
            return "file path %r is relative; give an absolute path" % target
        if not os.path.isfile(target):
            return "%s does not exist" % target
        if os.path.getsize(target) == 0:
            return "%s is empty" % target
        return None
    return "unknown evidence form (commit:<repo>@<sha>[,on=<ref>] or file:<abs path>)"


def _consume_ref(entry_id: str, tracker: str) -> str:
    return "orch consume %s%s" % (entry_id, "" if tracker == "root" else " --tracker " + tracker)


def apply_track_target(target: Dict[str, str], root: str, notify: bool,
                       retry_cmd: str) -> Dict[str, Any]:
    """One track target against the program home -> its result record."""
    tid, expect = target["track"], target["expect"]
    rec: Dict[str, Any] = {"track": tid, "expect": expect}
    repair = ("track show %s --cwd %s; then: %s" % (tid, root, retry_cmd))

    def failed(code: str, detail: str) -> Dict[str, Any]:
        rec.update(state="failed", code=code, detail=detail, repair=repair)
        return rec

    ok, item = run_track("show", [tid], root)
    if not ok:
        return failed(str(item.get("error")), str(item.get("message") or ""))
    state = expect_task_state(item, expect)
    if state is None:
        return failed("LABEL_NOT_FOUND", "no task labelled %r" % expect)
    if state == "done":
        rec["state"] = "already"
        return rec
    if state != "current":
        return failed("NOT_CURRENT", "current task is %s"
                      % json.dumps((item.get("currentTask") or {}).get("label")))
    ok, res = run_track("advance", [tid], root,
                        ["--expect", expect] + (["--notify"] if notify else []))
    if not ok:
        return failed(str(res.get("error")), str(res.get("message") or ""))
    rec["state"] = "applied"
    ok, after = run_track("show", [tid], root)
    if ok:
        rec["next"] = (after.get("currentTask") or {}).get("label")
        rec["blocked_by"] = after.get("blockedBy") or []
    return rec


def _target_line(rec: Dict[str, Any]) -> str:
    state = rec.get("state")
    if state == "applied":
        nxt = rec.get("next")
        blocked = rec.get("blocked_by") or []
        return "%s advanced → %s%s" % (
            rec["track"], json.dumps(nxt) if nxt else "complete",
            " (blocked by %s)" % ", ".join(blocked) if blocked else "")
    if state == "already":
        return "%s already done: %s" % (rec["track"], json.dumps(rec["expect"]))
    if state == "skipped":
        return "%s skipped: %s" % (rec["track"], rec.get("reason"))
    return "%s FAILED %s: %s" % (rec["track"], rec.get("code"), rec.get("detail"))


def cmd_consume(args: argparse.Namespace) -> int:
    repo_key, root, _ = repo_identity(args.repo)
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    path = tracker_path(repo_key, program, args.tracker)
    data = load_tracker(path)
    entry = find_entry(data, args.entry)
    if entry["status"] == "pending":
        raise OrchError("%s is pending -- nothing was spawned, so there is nothing "
                        "to consume. Close it instead if it is abandoned." % entry["entry"])
    retry = entry["status"] == "harvested"
    consumed = args.consumed or (entry.get("consumed_text") if retry else None)
    if not consumed or is_placeholder(consumed):
        raise OrchError(
            "consume requires --consumed '<what happened to the output>'.\n"
            "This entry's stated consumption was: %s" % entry["consumption"])
    evidence = list(args.evidence or (entry.get("evidence") if retry else None) or [])
    if not evidence:
        raise OrchError("consume requires at least one --evidence "
                        "(commit:<repo>@<sha>[,on=<ref>] or file:<abs path>).")
    skips = list(args.skip_target or [])
    if skips and (not args.reason or is_placeholder(args.reason)):
        raise OrchError("--skip-target needs --reason '<why>'.")

    bad = [(ev, why) for ev, why in ((ev, verify_evidence(ev)) for ev in evidence) if why]
    if bad:
        for ev, why in bad:
            print("evidence %s: %s" % (ev, why), file=sys.stderr)
        print("nothing recorded; %s unchanged." % entry["entry"], file=sys.stderr)
        return 1

    # The decision is durable before any effect is attempted.
    entry["status"] = "harvested"
    entry["consumed_text"] = consumed
    entry["evidence"] = evidence
    entry["consumed_at"] = entry.get("consumed_at") if retry and entry.get("consumed_at") \
        else _now()
    entry["updated_at"] = _now()
    save_tracker(path, data)

    exc_path = exception_path(repo_key, program, args.tracker, entry["entry"])
    prior = _load_json(exc_path)
    applied_before = {t.get("track") for t in prior.get("targets") or []
                      if t.get("state") == "applied"}
    retry_cmd = _consume_ref(entry["entry"], args.tracker)
    results = []
    advances = entry.get("advances")
    for item in advances if isinstance(advances, list) else []:
        if not isinstance(item, dict):
            print("plan %s: update by hand" % item)
            continue
        if item.get("track") in applied_before:
            results.append({"track": item["track"], "expect": item.get("expect"),
                            "state": "applied"})
            continue
        if item.get("track") in skips:
            results.append({"track": item["track"], "expect": item.get("expect"),
                            "state": "skipped", "reason": args.reason})
            continue
        results.append(apply_track_target(item, root, not args.no_notify, retry_cmd))

    for rec in results:
        if rec["track"] not in applied_before:
            print(_target_line(rec))
    failed = [r for r in results if r.get("state") == "failed"]
    if not failed:
        close_entry(repo_key, program, args.tracker, path, data, entry, consumed, args.repo)
        return 0

    now = _now()
    os.makedirs(exceptions_dir(repo_key, program), exist_ok=True)
    _save_json(exc_path, {
        "version": EXCEPTION_VERSION, "tracker": args.tracker, "entry": entry["entry"],
        "title": entry.get("title"), "created_at": prior.get("created_at") or now,
        "updated_at": now, "attempts": int(prior.get("attempts") or 0) + 1,
        "consumed": consumed, "evidence": evidence, "targets": results,
    })
    print("UNAPPLIED: %s stays harvested; exception at %s" % (entry["entry"], exc_path),
          file=sys.stderr)
    for rec in failed:
        print("  repair %s: %s" % (rec["track"], rec["repair"]), file=sys.stderr)
    print("  or, if a target should not move: %s --skip-target <id> --reason '<why>'"
          % retry_cmd, file=sys.stderr)
    return 3


def exception_block(repo_key: str, program: str) -> List[str]:
    """The UNAPPLIED CONSUMPTION block `orch resume` prints, or nothing."""
    lines: List[str] = []
    for rec in load_exceptions(repo_key, program):
        if not lines:
            lines.append("UNAPPLIED CONSUMPTION — decided, but agent-track was not "
                         "advanced. Repair, then re-run consume:")
        lines.append("  %s.%s %s (attempts %s)" % (rec.get("tracker"), rec.get("entry"),
                                                   rec.get("title"), rec.get("attempts")))
        for t in rec.get("targets") or []:
            if t.get("state") == "failed":
                lines.append("    %s %s: %s" % (t.get("track"), t.get("code"), t.get("detail")))
                lines.append("      repair: %s" % t.get("repair"))
    return lines


def status_text(entry: Dict[str, Any], repo_key: str, program: str, tracker: str) -> str:
    """The entry's status, marked `!track` when an unapplied consumption exists."""
    if entry.get("status") == "harvested" and os.path.exists(
            exception_path(repo_key, program, tracker, entry["entry"])):
        return "harvested !track"
    return entry["status"]


# --------------------------------------------------------------------------- #
# policy and overrides: how hard adherence is enforced, and every way out
# --------------------------------------------------------------------------- #

POLICY_LEVELS = ("off", "warn", "strict")
POLICY_VERSION = 1
OVERRIDE_WINDOW_DAYS = 7


def policy_path(repo_key: str, program: str) -> str:
    return os.path.join(program_dir(repo_key, program), "policy.json")


def enforcing_flag_path() -> str:
    """`<state root>/enforcing`: the Stop hook's shell prefilter skips Python without it.

    It may only ever over-report. A missing flag while a program enforces turns
    enforcement off silently, so it is created on every sighting of a non-`off`
    level and removed only when no program under the state root enforces.
    """
    return os.path.join(state_root(), "enforcing")


def ensure_enforcing_flag() -> None:
    path = enforcing_flag_path()
    if os.path.exists(path):
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o644))  # O_CREAT is atomic


def any_program_enforcing() -> bool:
    root = state_root()
    try:
        repos = os.listdir(root)
    except OSError:
        return False
    for repo in repos:
        rdir = os.path.join(root, repo)
        if not os.path.isdir(rdir):
            continue
        for program in os.listdir(rdir):
            level = _load_json(os.path.join(rdir, program, "policy.json")).get("level")
            if level in ("warn", "strict"):
                return True
    return False


def policy_level(repo_key: str, program: str) -> str:
    """The program's level; absent or unreadable means `off`. Heals the enforcing flag."""
    level = _load_json(policy_path(repo_key, program)).get("level")
    level = level if level in POLICY_LEVELS else "off"
    if level != "off":
        ensure_enforcing_flag()
    return level


def uses_agent_track(root: str) -> bool:
    """`<home root>/.track/` is a directory and `track` is on PATH. No subprocess."""
    return os.path.isdir(os.path.join(root, ".track")) and shutil.which("track") is not None


def cmd_policy(args: argparse.Namespace) -> int:
    repo_key, _, _ = repo_identity(args.repo)
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    if args.level is None:
        print(policy_level(repo_key, program))
        return 0
    if args.level not in POLICY_LEVELS:
        raise OrchError("policy level must be one of %s. Got %r."
                        % (", ".join(POLICY_LEVELS), args.level))
    _save_json(policy_path(repo_key, program),
               {"version": POLICY_VERSION, "level": args.level, "set_at": _now()})
    if args.level != "off":
        ensure_enforcing_flag()
    elif not any_program_enforcing():
        try:
            os.unlink(enforcing_flag_path())
        except FileNotFoundError:
            pass
    print("policy for program %s: %s" % (program, args.level))
    return 0


def overrides_path(repo_key: str, program: str) -> str:
    return os.path.join(program_dir(repo_key, program), "overrides.jsonl")


def append_override(repo_key: str, program: str, kind: str, tracker: str,
                    entry: str, targets: List[str], reason: str) -> None:
    path = overrides_path(repo_key, program)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": _now(), "kind": kind, "tracker": tracker,
                             "entry": entry, "targets": targets,
                             "reason": reason}) + "\n")


def recent_overrides(repo_key: str, program: str,
                     days: int = OVERRIDE_WINDOW_DAYS) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    try:
        with open(overrides_path(repo_key, program), "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return found
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        age = _age_seconds(rec.get("at"))
        if age is not None and age <= days * 86400:
            found.append(rec)
    return found


# --------------------------------------------------------------------------- #
# audit: report-only checks over the program's open entries
# --------------------------------------------------------------------------- #

CHECKPOINT_LABELS = ("Last durable milestone", "Verification",
                     "Uncertain external effects", "Next safe action")
VACUOUS_VALUES = {"continue", "ongoing", "in progress", "wip", "pending", "see above"}
CHECKPOINT_STALE_MIN = int(os.environ.get("ORCH_CHECKPOINT_STALE_MIN", 30))
HARVESTED_UNFINISHED_MIN = 10


def checkpoint_labels(text: str) -> Dict[str, str]:
    """Label -> value for the checkpoint labels a progress artifact carries.

    A label is a `Label: value` line, or a `## Label` heading whose value is
    the content up to the next heading. Matching on the label is
    case-insensitive.
    """
    wanted = {label.lower(): label for label in CHECKPOINT_LABELS}
    found: Dict[str, str] = {}
    heading: Optional[str] = None
    body: List[str] = []
    for raw in text.splitlines() + ["# end"]:
        line = raw.strip()
        if line.startswith("#"):
            if heading:
                found.setdefault(heading, "\n".join(body).strip())
            name = line.lstrip("#").strip().rstrip(":").lower()
            heading = wanted.get(name)
            body = []
            continue
        if heading:
            body.append(line)
        name, colon, value = line.partition(":")
        name = name.strip().lstrip("-* ").strip("*").strip().lower()
        if colon and name in wanted:
            found.setdefault(wanted[name], value.strip().strip("*").strip())
    return found


def _vacuous(value: str) -> bool:
    text = value.strip().rstrip(".").strip().lower()
    return is_placeholder(text) or text in VACUOUS_VALUES


def _entry_path(entry: Dict[str, Any], value: str) -> str:
    """A path from an entry, relative ones against the entry's worktree."""
    return value if os.path.isabs(value) else os.path.join(str(entry.get("worktree") or ""), value)


def audit_findings(repo_key: str, program: str, root: str, track: bool = True,
                   git: bool = True) -> List[Dict[str, Any]]:
    """Every audit finding. `track=False` skips `target-moved` (the only `track`
    call); `git=False` also skips `home-unbound`, whose identity lookup can fall
    back to git -- so `stop-check` spawns nothing."""
    findings: List[Dict[str, Any]] = []

    def add(code: str, tracker: str, entry: Optional[str], detail: str) -> None:
        findings.append({"code": code, "tracker": tracker, "entry": entry,
                         "detail": detail})

    exc_names = set()
    for rec in load_exceptions(repo_key, program):
        exc_names.add((rec.get("tracker"), rec.get("entry")))
        add("exception", str(rec.get("tracker")), rec.get("entry"),
            "unapplied consumption, %s attempt(s): %s" % (
                rec.get("attempts"), "; ".join(
                    "%s %s" % (t.get("track"), t.get("code"))
                    for t in rec.get("targets") or [] if t.get("state") == "failed")))

    now = datetime.now(timezone.utc).timestamp()
    for name, data in _read_all_trackers(repo_key, program, True, "root"):
        for entry in data["entries"]:
            eid = entry["entry"]
            status = entry.get("status")
            if status == "harvested":
                age = _age_seconds(entry.get("consumed_at") or entry.get("updated_at"))
                if (age is not None and age > HARVESTED_UNFINISHED_MIN * 60
                        and (name, eid) not in exc_names
                        and not os.path.exists(exception_path(repo_key, program, name, eid))):
                    add("harvested-unfinished", name, eid,
                        "harvested %d min ago with no exception file -- re-run "
                        "`%s`" % (age // 60, _consume_ref(eid, name)))
            if status != "running":
                continue
            artifact = entry.get("progress_artifact")
            if artifact:
                apath = _entry_path(entry, str(artifact))
                if not os.path.isfile(apath):
                    add("checkpoint-missing", name, eid, "%s does not exist" % apath)
                else:
                    stale = (now - os.path.getmtime(apath)) / 60
                    if stale > CHECKPOINT_STALE_MIN:
                        add("checkpoint-stale", name, eid, "%s last written %d min ago"
                            % (apath, stale))
                    try:
                        with open(apath, "r", encoding="utf-8") as fh:
                            labels = checkpoint_labels(fh.read())
                    except (OSError, UnicodeDecodeError):
                        labels = {}
                    bad = [label for label in CHECKPOINT_LABELS
                           if not labels.get(label) or _vacuous(labels[label])]
                    if bad:
                        add("checkpoint-incomplete", name, eid, "%s: %s absent, empty "
                            "or vacuous" % (apath, ", ".join(bad)))
            worktree = entry.get("worktree")
            if git and worktree and os.path.isdir(str(worktree)):
                try:
                    lkey, _, _, git_dir = local_identity(str(worktree))
                except OrchError:
                    lkey, git_dir = repo_key, ""
                if lkey != repo_key:
                    marker = read_home_marker(git_dir)
                    if not marker or _marker_names(marker) != (program, name, eid):
                        add("home-unbound", name, eid, "%s %s" % (
                            worktree, "has no home marker" if not marker else
                            "is bound to %s/%s/%s" % _marker_names(marker)))
            targets = track_targets(entry.get("advances")) if track else []
            if targets:
                for target in targets:
                    try:
                        ok, item = run_track("show", [target["track"]], root)
                    except OrchError:
                        break               # no `track`: nothing to compare against
                    if ok and expect_task_state(item, target.get("expect")) == "done":
                        add("target-moved", name, eid, "%s task %s is already done"
                            % (target["track"], json.dumps(target.get("expect"))))
    return findings


def cmd_audit(args: argparse.Namespace) -> int:
    repo_key, root, _ = repo_identity(args.repo)
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    findings = audit_findings(repo_key, program, root)
    # Overrides are decisions someone made, not defects: listed, never counted.
    overrides = recent_overrides(repo_key, program)
    if args.json:
        print(json.dumps({"program": program, "findings": findings,
                          "overrides": overrides}, indent=2))
        return 1 if findings else 0
    if not findings:
        print("audit: program %s clean" % program)
    else:
        for f in findings:
            print("%-22s %s%s  %s" % (f["code"], f["tracker"],
                                      "." + f["entry"] if f["entry"] else "", f["detail"]))
        print("%d finding%s" % (len(findings), "" if len(findings) == 1 else "s"))
    if overrides:
        print("\noverrides (last %d days)" % OVERRIDE_WINDOW_DAYS)
        for o in overrides:
            print("  %s %-15s %s.%s %s  %s" % (
                o.get("at"), o.get("kind"), o.get("tracker"), o.get("entry"),
                ",".join(o.get("targets") or []) or "-", o.get("reason")))
    return 1 if findings else 0


# --------------------------------------------------------------------------- #
# stop-check: the turn-end adherence check, a Stop hook
# --------------------------------------------------------------------------- #

def audit_summary(repo_key: str, program: str) -> Optional[str]:
    """One `audit:` line for resume and roster, or None when clean. Skips
    `target-moved` (no `track` call), so `orch audit` stays authoritative."""
    try:
        findings = audit_findings(repo_key, program, "", track=False)
    except OrchError:
        return None
    if not findings:
        return None
    counts: Dict[str, int] = {}
    for f in findings:
        counts[f["code"]] = counts.get(f["code"], 0) + 1
    return "audit: %d finding%s (%s) — orch audit" % (
        len(findings), "" if len(findings) == 1 else "s",
        ", ".join(code if n == 1 else "%s ×%d" % (code, n) for code, n in counts.items()))


LANE_CODES = ("checkpoint-missing", "checkpoint-stale", "checkpoint-incomplete")
ORCHESTRATOR_CODES = ("exception", "harvested-unfinished")


def _fs_resolvable(path: str) -> bool:
    """True when `repo_identity(path)` can answer without spawning git."""
    dirs = _fs_git_dirs(path)
    return dirs is not None and dirs[1].endswith(".git")


def _fs_toplevel(start: str) -> Optional[str]:
    """The worktree top-level containing `start`, from the filesystem only."""
    here = os.path.realpath(start)
    if not os.path.isdir(here):
        here = os.path.dirname(here)
    while True:
        if os.path.exists(os.path.join(here, ".git")):
            return here
        parent = os.path.dirname(here)
        if parent == here:
            return None
        here = parent


def stop_obligations(repo_key: str, program: str, cwd: str
                     ) -> Optional[List[Dict[str, Any]]]:
    """This session's outstanding findings, or None when its role is ambiguous.

    Not either/or: a lane session owes its entry's checkpoint AND the
    orchestrator obligations of the tracker it owns (its `child_tracker`, if
    any); a non-lane session owns `root`. A sub-orchestrator gets both, and the
    root is never blocked by a grandchild's exception."""
    top = _fs_toplevel(cwd)
    matches = []
    for name, data in _read_all_trackers(repo_key, program, True, "root"):
        for entry in data["entries"]:
            wt = entry.get("worktree")
            if top and wt and os.path.realpath(str(wt)) == top:
                matches.append((name, entry))
    if len(matches) > 1:
        return None                 # an inherited worktree: whoami's view too
    findings = audit_findings(repo_key, program, "", track=False, git=False)
    if len(matches) == 1 and matches[0][1].get("status") == "running":
        name, entry = matches[0]
        owned = entry.get("child_tracker")
        return [f for f in findings
                if (f["code"] in LANE_CODES and f["tracker"] == name
                    and f["entry"] == entry["entry"])
                or (owned and f["code"] in ORCHESTRATOR_CODES and f["tracker"] == owned)]
    return [f for f in findings if f["code"] in ORCHESTRATOR_CODES and f["tracker"] == "root"]


def stop_reason(repo_key: str, program: str, obligations: List[Dict[str, Any]]) -> str:
    lines: List[str] = []
    checkpoints: Dict[str, List[str]] = {}
    for f in obligations:
        if f["code"] in LANE_CODES:
            checkpoints.setdefault(str(f["entry"]), []).append(f["detail"])
    for eid, details in checkpoints.items():
        lines.append("CHECKPOINT REQUIRED for %s: %s. Update it with the last durable "
                     "milestone, verification evidence, uncertain external effects "
                     "and one safe next action, then stop." % (eid, "; ".join(details)))
    excs = {(str(r.get("tracker")), str(r.get("entry"))): r
            for r in load_exceptions(repo_key, program)}
    for f in obligations:
        if f["code"] == "exception":
            rec = excs.get((f["tracker"], str(f["entry"]))) or {}
            failed = [t for t in rec.get("targets") or [] if t.get("state") == "failed"]
            if not failed:
                lines.append("UNAPPLIED CONSUMPTION %s: %s" % (f["entry"], f["detail"]))
            for t in failed:
                lines.append("UNAPPLIED CONSUMPTION %s: %s %s — %s" % (
                    f["entry"], t.get("track"), t.get("code"), t.get("repair")))
        elif f["code"] == "harvested-unfinished":
            lines.append("UNFINISHED CONSUMPTION %s: %s" % (f["entry"], f["detail"]))
        elif f["code"] == "lane-skill-not-loaded":
            lines.append("Load the working-a-lane skill with the Skill tool, then "
                         "finish as its report contract says.")
    return "\n".join(lines)


def stop_fingerprint(obligations: List[Dict[str, Any]]) -> str:
    keys = sorted("%s:%s.%s" % (f["code"], f["tracker"], f["entry"]) for f in obligations)
    return hashlib.sha256("\n".join(keys).encode("utf-8")).hexdigest()


def stop_block_path(repo_key: str, program: str, session_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", session_id)
    return os.path.join(program_dir(repo_key, program), "stop-blocks", safe + ".json")


# A SubagentStop payload's cwd is the PARENT's, so a subagent is matched to its
# lane by the `orch_entry:` line of its spawn prompt -- the first transcript
# line -- never by directory. Both reads are capped file reads.
TRANSCRIPT_HEAD_CAP = 256 * 1024
TRANSCRIPT_SKILL_CAP = 8 * 1024 * 1024
LANE_SKILL = "working-a-lane"
_SKILL_CALL_RE = re.compile(r'"name"\s*:\s*"Skill"')


def _strings(node: Any) -> List[str]:
    if isinstance(node, str):
        return [node]
    if isinstance(node, dict):
        return [s for v in node.values() for s in _strings(v)]
    if isinstance(node, list):
        return [s for v in node for s in _strings(v)]
    return []


def transcript_labels(path: Any) -> Dict[str, str]:
    """The prompt labels on a subagent transcript's first line, or {}."""
    if not isinstance(path, str) or not os.path.isfile(path):
        return {}
    with open(path, "rb") as fh:
        head = fh.readline(TRANSCRIPT_HEAD_CAP).decode("utf-8", "replace")
    try:
        texts = _strings(json.loads(head))
    except ValueError:
        texts = [head.replace("\\n", "\n")]   # truncated: scan the raw line
    return prompt_labels(*texts)


def transcript_loaded_lane_skill(path: str) -> Optional[bool]:
    """Whether the transcript holds a Skill call naming working-a-lane; None
    when it is over the cap and the check is skipped."""
    if os.path.getsize(path) > TRANSCRIPT_SKILL_CAP:
        return None
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if LANE_SKILL in line and _SKILL_CALL_RE.search(line):
                return True
    return False


def subagent_obligations(repo_key: str, program: str, labels: Dict[str, str],
                         transcript: str) -> List[Dict[str, Any]]:
    """Lane obligations only, for the entry a subagent's prompt names."""
    path = tracker_path(repo_key, program, labels.get(LABEL_TRACKER) or "root")
    if not os.path.isfile(path):
        return []
    try:
        entry = find_entry(load_tracker(path), str(labels.get(LABEL_ENTRY)))
    except OrchError:
        return []
    name, eid = labels.get(LABEL_TRACKER) or "root", entry["entry"]
    found = [f for f in audit_findings(repo_key, program, "", track=False, git=False)
             if f["code"] in LANE_CODES and f["tracker"] == name and f["entry"] == eid]
    if transcript_loaded_lane_skill(transcript) is False:
        found.append({"code": "lane-skill-not-loaded", "tracker": name, "entry": eid,
                      "detail": "no Skill call for %s" % LANE_SKILL})
    return found


def cmd_stop_check(args: argparse.Namespace) -> int:
    """Block (strict) or report (warn) a turn end that leaves an obligation.

    A Stop hook in every session, so: no `track` or git subprocess, and silent
    with exit 0 on every error path -- a crashing Stop hook is worse than none.
    """
    try:
        return _stop_check(args)
    except Exception:
        return 0


def _stop_check(args: argparse.Namespace) -> int:
    payload = hook_payload() if args.format == "hook" else {}
    cwd = _hook_cwd() if args.format == "hook" else None
    cwd = cwd or os.path.realpath(args.repo)
    override = os.environ.get("ORCH_HOME")
    if not _fs_resolvable(cwd) or (override and not _fs_resolvable(override)):
        return 0
    repo_key, _, _ = repo_identity(cwd)
    if not list_programs(repo_key):
        return 0
    # Every enforcing program, not just an unambiguous one: refusing to guess
    # is right for a command that writes, but here it would switch enforcement
    # off without a word in any repo that holds two programs.
    try:
        programs = [resolve_program(repo_key, args.program, getattr(args, "repo", "."))]
    except OrchError:
        programs = [p["program"] for p in list_programs(repo_key)]
    event = payload.get("hook_event_name") or "Stop"
    subagent = event == "SubagentStop"
    labels: Dict[str, str] = {}
    transcript = payload.get("agent_transcript_path")
    if subagent:
        # Never the cwd role check: the cwd is the parent's. Lane obligations
        # only, for the entry the subagent's own spawn prompt names.
        labels = transcript_labels(transcript)
        ref = str(labels.get(LABEL_ENTRY) or "").strip()
        if not ref or ref.lower() == "none":
            return 0
        if labels.get(LABEL_PROGRAM):
            programs = [p["program"] for p in list_programs(repo_key)
                        if p["program"] == labels[LABEL_PROGRAM]]
    found = []  # (program, level, obligations)
    for program in programs:
        level = policy_level(repo_key, program)
        if level == "off":
            continue
        obligations = (subagent_obligations(repo_key, program, labels, str(transcript))
                       if subagent else stop_obligations(repo_key, program, cwd))
        if obligations:
            found.append((program, level, obligations))
    if not found:
        return 0
    text = "\n\n".join(stop_reason(repo_key, program, obligations)
                       for program, _, obligations in found)
    if args.format != "hook":
        print(text)
        return 0

    session_id = payload.get("agent_id" if subagent else "session_id")
    session_id = session_id if isinstance(session_id, str) and session_id else None
    if subagent and session_id:
        session_id = "agent-" + session_id      # the loop guard is per subagent
    fingerprint = hashlib.sha256("|".join(
        "%s=%s" % (program, stop_fingerprint(obligations))
        for program, _, obligations in found).encode("utf-8")).hexdigest()
    records = ([stop_block_path(repo_key, program, session_id) for program, _, _ in found]
               if session_id else [])
    suppressed = bool(payload.get("stop_hook_active")) or session_id is None
    if not suppressed and all(_load_json(r).get("fingerprint") == fingerprint
                              for r in records):
        suppressed = True
    if any(level == "strict" for _, level, _ in found) and not suppressed:
        for record in records:
            _save_json(record, {"fingerprint": fingerprint, "at": _now()})
        print(json.dumps({"decision": "block", "reason": text}))
    else:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": event, "additionalContext": text}}))
    return 0



def tracker_names(pdir: str) -> List[str]:
    """Tracker ids in a program directory, by NAME and never by parseability.

    The program directory is also home to eleven sidecar records -- budget.json,
    compaction.json, rotation.json, transcripts.json, wake.json and the warn
    markers -- and
    `load_tracker` rejects anything without a matching schema version, so code
    that listed every `*.json` here treated a sidecar as a tracker. Two callers
    did, and each failed differently: the recursive reader aborted its whole
    comprehension on the first sidecar it met (callers swallowing OrchError then
    saw an empty program, which is why the FAN-OUT advisory reported zero open
    dispatches from the moment a program acquired any sidecar, and why `whoami`
    failed with a complaint about budget.json), while the not-found message
    offered `compaction` as a tracker id the reader could pass.

    Filtering on the name is what makes a genuinely corrupt tracker still raise.
    """
    if not os.path.isdir(pdir):
        return []
    return sorted(f[:-5] for f in os.listdir(pdir)
                  if f.endswith(".json") and TRACKER_ID.fullmatch(f[:-5]))


def _read_all_trackers(repo_key: str, program: str,
                       recursive: bool, tracker_id: str
                       ) -> List[Tuple[str, Dict[str, Any]]]:
    pdir = program_dir(repo_key, program)
    if recursive:
        return [(n, load_tracker(os.path.join(pdir, n + ".json")))
                for n in tracker_names(pdir)]

    # Named tracker: a bad id or a never-minted one must FAIL, not read as an
    # empty program. Those two look identical to the caller otherwise, which is
    # how a typo'd tracker id becomes a silent "nothing in flight".
    check_tracker_id(tracker_id)
    path = os.path.join(pdir, tracker_id + ".json")
    if not os.path.exists(path):
        # Tracker-shaped names only, for the same reason the recursive branch
        # filters: listing every `*.json` here named the sidecars as trackers and
        # invited the reader to pass `--tracker compaction`.
        existing = tracker_names(pdir)
        raise OrchError(
            "no tracker %r in program %r. Existing trackers: %s"
            % (tracker_id, program, ", ".join(existing) or "(none)")
        )
    return [(tracker_id, load_tracker(path))]


def cmd_roster(args: argparse.Namespace) -> int:
    repo_key, _, _ = repo_identity(args.repo)
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    trackers = _read_all_trackers(repo_key, program, args.recursive, args.tracker)

    if args.json:
        print(json.dumps(
            {name: data["entries"] for name, data in trackers}, indent=2))
        return 0

    level = policy_level(repo_key, program)
    if level != "off":
        print("policy: %s" % level)

    if not trackers:
        print("no trackers for program %r" % program)
        return 0

    total = 0
    for name, data in trackers:
        print("%s  (program %s, plan_doc %s)"
              % (name, data["program"], data.get("plan_doc") or "-"))
        if not data["entries"]:
            print("  (no open entries)")
        for entry in data["entries"]:
            total += 1
            print("  " + entry_summary(
                entry, status_text(entry, repo_key, program, name)))
    print("\n%d open entr%s. This is RECORDED intent, not liveness -- reconcile "
          "against the substrate before acting."
          % (total, "y" if total == 1 else "ies"))
    summary = audit_summary(repo_key, program)
    if summary:
        print(summary)
    return 0


def cmd_render(args: argparse.Namespace) -> int:
    repo_key, _, _ = repo_identity(args.repo)
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    trackers = _read_all_trackers(repo_key, program, args.recursive, args.tracker)
    print("# Open dispatches - %s\n" % program)
    for name, data in trackers:
        print("## %s\n" % name)
        if not data["entries"]:
            print("_none_\n")
            continue
        print("| entry | status | agent | title | advances | consumption |")
        print("|---|---|---|---|---|---|")
        for e in data["entries"]:
            advances = e["advances"]
            adv = (", ".join(advance_label(a) for a in advances)
                   if isinstance(advances, list) else advances)
            print("| %s | %s | %s | %s | %s | %s |" % (
                e["entry"], status_text(e, repo_key, program, name), e.get("session_name")
                or (e.get("agent_id") or "-")[:8],
                e["title"], adv, e["consumption"]))
        print()
    return 0


def cmd_whoami(args: argparse.Namespace) -> int:
    """Recover a sub-orchestrator's tracker id from its worktree.

    Only unambiguous when the worker has its own worktree. Returns nothing
    rather than a guess otherwise: a child that guesses and then mints creates
    two tracker files for one job, each internally consistent.
    """
    repo_key, root, _ = repo_identity(args.repo)
    worktree = os.path.realpath(args.worktree or os.getcwd())
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    matches = []
    for name, data in _read_all_trackers(repo_key, program, True, "root"):
        for entry in data["entries"]:
            if os.path.realpath(entry["worktree"]) == worktree:
                matches.append((name, entry))
    if not matches:
        print("no entry matches worktree %s.\nAsk your parent for your "
              "tracker_id; do not mint one." % worktree, file=sys.stderr)
        return 1
    if len(matches) > 1:
        print("ambiguous: %d entries share worktree %s (inherited worktrees "
              "cannot be disambiguated this way). Ask your parent."
              % (len(matches), worktree), file=sys.stderr)
        return 1
    name, entry = matches[0]
    print(entry.get("child_tracker") or "")
    print("parent tracker %s, entry %s, brief %s"
          % (name, entry["entry"], entry["brief_path"]), file=sys.stderr)
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    """Drop entries whose agent is no longer alive.

    The alive set is supplied by the caller, not queried here -- this script
    knows nothing about any substrate. Safe because nothing durable lives in the
    tracker: provenance has already graduated into the repo.
    """
    repo_key, _, _ = repo_identity(args.repo)
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    alive = {a.strip() for a in (args.alive or "").split(",") if a.strip()}
    if not alive and not args.assume_none_alive:
        raise OrchError(
            "pass --alive <id,id,...> with the substrate's live agent ids, or "
            "--assume-none-alive to prune every entry that has an agent id.\n"
            "Refusing to guess: an empty alive set would delete everything."
        )
    dropped = []
    for name, data in _read_all_trackers(repo_key, program, args.recursive,
                                         args.tracker):
        keep = []
        for entry in data["entries"]:
            agent = entry.get("agent_id")
            if agent and agent not in alive:
                dropped.append((name, entry))
            else:
                keep.append(entry)
        if len(keep) != len(data["entries"]) and not args.dry_run:
            data["entries"] = keep
            save_tracker(tracker_path(repo_key, program, name), data)
    verb = "would drop" if args.dry_run else "dropped"
    for name, entry in dropped:
        print("%s %s/%s (%s) agent=%s"
              % (verb, name, entry["entry"], entry["title"],
                 (entry.get("agent_id") or "-")[:8]))
    if not dropped:
        print("nothing to prune")
    return 0


# --------------------------------------------------------------------------- #
# inbox: queued input for a running agent
# --------------------------------------------------------------------------- #
#
# The one place this file accepts MANY writers. Everything else here is
# single-writer by design (Principle 3), and the inbox earns its exception two
# ways:
#
#   * Appends only. A sender appends one line and never mutates another; a line
#     once written never moves, so line INDEX is a stable name for an item.
#     A single small append under O_APPEND lands whole, so concurrent senders
#     interleave lines but never corrupt one.
#   * One reader. Only the addressed agent drains, and the cursor -- the only
#     mutable file -- therefore still has exactly one writer.
#
# That combination is what removes the race that makes sending to a running
# agent unsafe: nobody sends, everybody appends, and the receiver decides when
# to look. There is no check-then-send window to lose.

INBOX_KINDS = ("approval", "correction", "task", "answer", "question", "fyi")

# A line is refused above this size rather than truncated. Single-write appends
# are atomic only while they stay small, and an item too big for one line is a
# document -- so it belongs in a file the item points at, exactly as a brief
# does. Truncating instead would corrupt the item silently.
MAX_ITEM_BYTES = 4000


def inbox_dir(repo_key: str, program: str) -> str:
    return os.path.join(program_dir(repo_key, program), "inbox")


def inbox_slug(target: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]", "_", target.strip())
    if not slug or slug in (".", "..") or len(slug) > 120:
        raise OrchError("inbox target %r is not a usable name" % target)
    return slug


def inbox_paths(repo_key: str, program: str, target: str) -> Tuple[str, str]:
    base = os.path.join(inbox_dir(repo_key, program), inbox_slug(target))
    return base + ".jsonl", base + ".cursor"


def claims_path(repo_key: str) -> str:
    return os.path.join(state_root(), repo_key, "inbox-claims.json")


def _load_claims(repo_key: str) -> Dict[str, Any]:
    try:
        with open(claims_path(repo_key), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _worktree_key(start: str) -> str:
    """This agent's worktree, realpathed.

    Sound as an identity only because of the skill's standing rule that a
    worktree has exactly one writer. If that rule is broken, two agents claim
    one inbox and both drain it -- which is why the rule is a rule.
    """
    return os.path.realpath(_git(["rev-parse", "--show-toplevel"], start))


def _claimed_program(repo_key: str, start: str) -> Optional[str]:
    """The program this worktree's inbox claim names, or None. Never raises."""
    try:
        claim = _load_claims(repo_key).get(_worktree_key(start)) or {}
    except (OrchError, OSError):
        return None
    program = claim.get("program")
    return program if isinstance(program, str) and program else None


def resolve_target(args: argparse.Namespace, repo_key: str
                   ) -> Tuple[Optional[str], Optional[str]]:
    """Return (program, target), or (None, None) when this agent has no inbox.

    Order: explicit flag, then the claim recorded for this worktree, then the
    environment. Never guessed: an agent that drains an inbox addressed to
    someone else consumes input meant for another lane, and the sender has no
    way to discover that it happened.

    The claim outranks ORCH_INBOX_TARGET deliberately. A claim is something an
    agent did on purpose with a role name; the environment variable is a default
    injected per-agent by the substrate, carrying the agent's own id. Ranking
    the injected default higher meant an orchestrator that claimed `root` still
    drained a UUID nobody addresses -- and worse, an agent-id target cannot be
    handed to a successor, because the successor has a different id. The
    environment stays as the fallback for agents that never claim, which is the
    case it was added for: a worker addressing its own inbox without having been
    told its id.
    """
    program = getattr(args, "program", None)
    explicit = getattr(args, "to", None)
    if explicit:
        return (program or resolve_program(repo_key, None, args.repo)), explicit
    claim = _load_claims(repo_key).get(_worktree_key(args.repo))
    if claim and claim.get("target"):
        return (program or claim.get("program") or "default"), claim["target"]
    from_env = os.environ.get("ORCH_INBOX_TARGET")
    if from_env:
        return (program or resolve_program(repo_key, None, args.repo)), from_env
    return None, None


def resolve_target_quietly(args: argparse.Namespace, repo_key: str
                           ) -> Tuple[Optional[str], Optional[str]]:
    """`resolve_target`, except an unresolvable `--to` with no claim is "no inbox".

    The turn-end hook drains `--to <agent-id>` for every agent. In a repo with
    several programs and an agent that never claimed an inbox, `resolve_program`
    refuses to guess -- correctly, for every command that would write. For a
    read of an inbox nobody addresses, the refusal is only noise, and it fires
    on every turn. `resolve_program` itself is left alone.
    """
    try:
        return resolve_target(args, repo_key)
    except OrchError:
        if getattr(args, "to", None) and not _claimed_program(repo_key, args.repo):
            return None, None
        raise


def _read_pending(log: str, cursor: str) -> Tuple[List[Dict[str, Any]], int]:
    """Return (undelivered items, total line count)."""
    try:
        with open(log, "r", encoding="utf-8") as fh:
            lines = [ln for ln in fh.read().splitlines() if ln.strip()]
    except FileNotFoundError:
        return [], 0
    delivered = 0
    try:
        with open(cursor, "r", encoding="utf-8") as fh:
            delivered = int(json.load(fh).get("delivered", 0))
    except (FileNotFoundError, ValueError, TypeError):
        delivered = 0
    items = []
    for index, line in enumerate(lines[delivered:], start=delivered + 1):
        try:
            item = json.loads(line)
        except ValueError:
            item = {"kind": "fyi", "body": line, "malformed": True}
        item["index"] = index
        items.append(item)
    return items, len(lines)


def _advance_cursor(cursor: str, delivered: int) -> None:
    os.makedirs(os.path.dirname(cursor), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(cursor), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"delivered": delivered, "at": _now()}, fh)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, cursor)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def render_inbox(items: List[Dict[str, Any]], target: str) -> str:
    head = "INBOX — %d queued item%s for `%s`, delivered now and cleared." % (
        len(items), "" if len(items) == 1 else "s", target)
    parts = [head, ""]
    for item in items:
        meta = [str(item.get("kind", "fyi"))]
        if item.get("from"):
            meta.append("from %s" % item["from"])
        if item.get("at"):
            meta.append(str(item["at"]))
        if item.get("ref"):
            meta.append("ref %s" % item["ref"])
        parts.append("[%d] %s" % (item.get("index", 0), " · ".join(meta)))
        parts.append(str(item.get("body", "")).strip())
        parts.append("")
    # The steer matters more than the items. This is the exact moment an
    # orchestrator starts doing the work itself, because it has just been handed
    # something small and its context is already loaded.
    parts.append(
        "These are queued inputs, not a brief. Route each through the "
        "delegate-or-inline decision before acting, and keep this turn bounded."
    )
    return "\n".join(parts).strip() + "\n"


def _write_claims(repo_key: str, claims: Dict[str, Any]) -> None:
    path = claims_path(repo_key)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(claims, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def cmd_inbox_claim(args: argparse.Namespace) -> int:
    repo_key, _, _ = repo_identity(args.repo)
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    worktree = _worktree_key(args.repo)
    claims = _load_claims(repo_key)
    prior = claims.get(worktree)
    if prior and prior.get("target") != args.target and not args.force:
        raise OrchError(
            "worktree %s is already claimed by %r (program %r).\n"
            "Two agents draining one inbox split its items; pass --force only "
            "if you know the prior claimant is gone."
            % (worktree, prior.get("target"), prior.get("program"))
        )
    # The claim is keyed by worktree, so a second worktree claiming the same
    # TARGET is not a conflict this map can represent -- both entries are valid
    # and both agents drain. That is the failure a rotation into a fresh
    # worktree produces, and it is silent from either side, so it is refused
    # here rather than warned about. `orch rotate claim` is the sanctioned
    # takeover: it removes the predecessor's claim in the same write.
    others = [w for w, c in claims.items()
              if c.get("target") == args.target and w != worktree]
    if others and not args.force:
        raise OrchError(
            "%r is already claimed by another worktree:\n  %s\n"
            "Claiming it here would leave two claimants for one inbox, and "
            "while both agents live both drain it -- items split, and no sender "
            "can tell. If you are replacing that agent, use the rotation "
            "protocol (`orch rotate begin` in the predecessor, `orch rotate "
            "claim` here) which transfers the claim instead of duplicating it. "
            "Pass --force only if that worktree's agent is already gone."
            % (args.target, "\n  ".join(others))
        )
    for stale in others:                      # only reachable under --force
        claims.pop(stale, None)
    claims[worktree] = {"target": args.target, "program": program,
                        "at": _now()}
    _write_claims(repo_key, claims)
    print("inbox for %s claimed by %r (program %s)"
          % (worktree, args.target, program))
    if others:
        print("released stale claim(s): %s" % ", ".join(others))
    return 0


def cmd_inbox_release(args: argparse.Namespace) -> int:
    """Release one explicitly identified inbox claim.

    A release must name both the worktree key and the inbox target recorded
    there. Worktrees may be gone by the time a stale claim is cleaned up, so
    the path is normalized but intentionally not required to exist.
    """
    repo_key, _, _ = repo_identity(args.repo)
    worktree = os.path.realpath(args.worktree)
    claims = _load_claims(repo_key)
    claim = claims.get(worktree)
    if not claim:
        raise OrchError(
            "no inbox claim recorded for worktree %s; refusing to release a "
            "different claimant" % worktree
        )
    if claim.get("target") != args.target:
        raise OrchError(
            "worktree %s is claimed by %r (program %r), not %r; refusing "
            "mismatched release"
            % (worktree, claim.get("target"), claim.get("program"), args.target)
        )
    if args.program and claim.get("program") != args.program:
        raise OrchError(
            "worktree %s claim belongs to program %r, not %r; refusing "
            "mismatched release"
            % (worktree, claim.get("program"), args.program)
        )
    claims.pop(worktree)
    _write_claims(repo_key, claims)
    print("released inbox claim for %s from %r (program %s)"
          % (worktree, args.target, claim.get("program", "default")))
    return 0


def cmd_inbox_send(args: argparse.Namespace) -> int:
    repo_key, _, _ = repo_identity(args.repo)
    if not args.to:
        raise OrchError("--to is required when sending; a sender never guesses "
                        "whose inbox it is writing to")
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    if is_placeholder(args.body):
        raise OrchError("--body must say something actionable")
    item = {
        "at": _now(),
        "kind": args.kind,
        "from": args.sender or os.environ.get("ORCH_INBOX_TARGET") or "unknown",
        "body": args.body,
    }
    if args.ref:
        item["ref"] = args.ref
    line = json.dumps(item, sort_keys=True) + "\n"
    encoded = line.encode("utf-8")
    if len(encoded) > MAX_ITEM_BYTES:
        raise OrchError(
            "item is %d bytes, over the %d-byte line limit.\n"
            "Write the detail to a file and send a body that points at it -- "
            "the same reason a brief is a file." % (len(encoded), MAX_ITEM_BYTES)
        )
    log, _ = inbox_paths(repo_key, program, args.to)
    os.makedirs(os.path.dirname(log), exist_ok=True)
    # One open, one write, one close: appends interleave but never tear.
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, encoded)
    finally:
        os.close(fd)
    if not args.quiet:
        print("queued %s for %s" % (args.kind, args.to))
    return 0


def cmd_inbox_peek(args: argparse.Namespace) -> int:
    repo_key, _, _ = repo_identity(args.repo)
    program, target = resolve_target_quietly(args, repo_key)
    if not target:
        if not args.quiet:
            print("no inbox claimed for this worktree")
        return 3
    log, cursor = inbox_paths(repo_key, program, target)
    items, _ = _read_pending(log, cursor)
    if not items:
        if not args.quiet:
            print("inbox for %s is empty" % target)
        return 3
    if not args.quiet:
        kinds = ", ".join(sorted({str(i.get("kind", "fyi")) for i in items}))
        print("%d pending for %s (%s)" % (len(items), target, kinds))
    return 0


def cmd_inbox_drain(args: argparse.Namespace) -> int:
    """Print undelivered items and advance the cursor.

    Silent and successful when there is nothing to do, because this runs from a
    turn-end hook on every turn. A drain that printed or failed when idle would
    make the hook cost tokens forever, and the first thing anyone would do is
    remove the hook.
    """
    if args.format == "hook" and args.repo == ".":
        # A turn-end hook is not guaranteed to run in the directory the agent is
        # working in, and the harness says so by putting `cwd` in the payload it
        # pipes to the hook. Trusting the process cwd instead is how the hook
        # silently drains the wrong repo's inbox, or none at all.
        args.repo = _hook_cwd() or args.repo
    try:
        repo_key, _, _ = repo_identity(args.repo)
        program, target = resolve_target_quietly(args, repo_key)
    except OrchError:
        # A hook fires everywhere, including outside a repo and in sessions
        # that never orchestrated anything. Refusing loudly there would train
        # the human to delete the hook.
        if args.format == "hook":
            return 0
        raise
    if not target:
        return 0
    log, cursor = inbox_paths(repo_key, program, target)
    items, total = _read_pending(log, cursor)
    if not items:
        return 0
    text = render_inbox(items, target)
    # Cursor advances only after the text is in hand, and the caller must
    # deliver what it printed: a drain whose output is discarded loses the
    # items. That is why nothing but the receiver may drain.
    _advance_cursor(cursor, total)
    if args.format == "json":
        print(json.dumps({"target": target, "items": items}, indent=2))
    elif args.format == "hook":
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "Stop",
            "additionalContext": text,
        }}))
    else:
        print(text, end="")
    return 0


_HOOK_PAYLOAD: Optional[Dict[str, Any]] = None
_HOOK_PAYLOAD_READ = False


def hook_payload() -> Dict[str, Any]:
    """The turn-end hook's JSON payload, or {} when not running as a hook.

    Read at most once, because stdin is not re-readable. Silent on every
    failure path: an interactive invocation has a terminal on stdin and must not
    block, and a payload that is absent or unparseable is simply not a hook
    invocation.
    """
    global _HOOK_PAYLOAD, _HOOK_PAYLOAD_READ
    if _HOOK_PAYLOAD_READ:
        return _HOOK_PAYLOAD or {}
    _HOOK_PAYLOAD_READ = True
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        raw = sys.stdin.read(1 << 20)
    except (OSError, ValueError):
        return {}
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    _HOOK_PAYLOAD = parsed if isinstance(parsed, dict) else None
    return _HOOK_PAYLOAD or {}


def _hook_cwd() -> Optional[str]:
    cwd = hook_payload().get("cwd")
    return cwd if isinstance(cwd, str) and os.path.isdir(cwd) else None


def cmd_inbox_list(args: argparse.Namespace) -> int:
    repo_key, _, _ = repo_identity(args.repo)
    program, target = resolve_target(args, repo_key)
    if not target:
        raise OrchError("no inbox target; pass --to or run `orch inbox claim`")
    log, cursor = inbox_paths(repo_key, program, target)
    items, total = _read_pending(log, cursor)
    pending_from = total - len(items) + 1
    if not args.all:
        print("%s: %d delivered, %d pending" % (target, total - len(items),
                                                len(items)))
        for item in items:
            line = "  [%d] %s %s" % (item.get("index", 0), item.get("kind"),
                                     item.get("body", ""))
            print(line[:200])
        return 0
    try:
        with open(log, "r", encoding="utf-8") as fh:
            lines = [ln for ln in fh.read().splitlines() if ln.strip()]
    except FileNotFoundError:
        lines = []
    for index, line in enumerate(lines, start=1):
        mark = "pending " if index >= pending_from else "delivered"
        print("%s [%d] %s" % (mark, index, line[:400]))
    return 0


# --------------------------------------------------------------------------- #
# cost: what the orchestrator's own context is charging per step
# --------------------------------------------------------------------------- #
#
# Measured on a real program: identical work cost $0.42 per model call while the
# orchestrator carried 118K of context, $1.35 at 668K, and $0.23 after an
# auto-compaction dropped it to 88K. Cache reads were 61% of the bill, output
# 16%, and reasoning tokens only ~3%.
#
# The consequence is the point of this section: an orchestrator's context is not
# a private convenience, it is a **tax on every remaining step of the program**.
# A 20K tool result read once is 20K re-read on every subsequent call. Nothing
# in a token count makes that visible, so the numbers are computed here instead.

# Per-million-token rates, USD. An ESTIMATE for advisory purposes, current as of
# 2026-09; override with ORCH_RATES (JSON) or <program>/rates.json rather than
# editing this table, so a price change does not need a code change.
#
# Keep a row for every tier actually in use. An earlier table carried only
# `haiku` and `sonnet`, so every Opus and Fable call fell through to `default` --
# which was still priced at the Claude 3/4 era $15/$75. Cache reads are the
# majority of any orchestration bill, and that row had them at $1.50 against a
# real $0.50, so `orch cost` overstated a measured session by 3x on rates alone.
# `default` is deliberately the Opus row now: an unrecognised model is far more
# likely to be a new frontier model than a cheap one, and erring high makes the
# budget advisory fire early rather than never.
# Rates live in the `context-economy` plugin's `spend.py`, which owns them for
# every session rather than only for an orchestration program. There is
# deliberately no fallback copy here: the measured failure this guards against
# was a rate table three model generations stale in ONE place, reporting $1,025
# for a session that cost $127. A second copy that silently takes over when the
# first cannot be found reproduces exactly that bug, so a missing spend.py is an
# error with a fix attached, not a quiet degradation.
SPEND_SEARCH_DIRS = (
    os.environ.get("SPEND_SKILL_DIR") or "",
    os.path.join(os.environ.get("CLAUDE_PLUGIN_ROOT") or "", "..",
                 "context-economy"),
    # ../../../../.. from scripts/orch.py is plugins/, where a sibling plugin
    # lives in a source checkout of this marketplace.
    os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.realpath(__file__)))))), "context-economy"),
    os.path.join(os.path.expanduser("~"), ".claude", "plugins", "context-economy"),
    os.path.join(os.path.expanduser("~"), ".agents", "plugins", "context-economy"),
)


def find_spend() -> Optional[str]:
    for directory in SPEND_SEARCH_DIRS:
        if not directory:
            continue
        path = os.path.join(directory, "scripts", "spend.py")
        if os.path.isfile(path):
            return os.path.realpath(path)
    return None


_SPEND_MODULE: Any = None


def _spend_module():
    global _SPEND_MODULE
    if _SPEND_MODULE is not None:
        return _SPEND_MODULE
    path = find_spend()
    if not path:
        raise OrchError(
            "cost reporting needs the `context-economy` plugin, which owns the "
            "model rate table. Install it from this marketplace, or set "
            "SPEND_SKILL_DIR to its plugin directory.")
    import importlib.util
    spec = importlib.util.spec_from_file_location("spend", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _SPEND_MODULE = module
    return module

# Context thresholds, in tokens. The first is where the per-step tax starts to
# dominate; the second is where rotating is almost always cheaper than continuing.
CONTEXT_WARN = int(os.environ.get("ORCH_CONTEXT_WARN", 250_000))
CONTEXT_URGENT = int(os.environ.get("ORCH_CONTEXT_URGENT", 400_000))
# Model calls since the most recent human turn, past which the turn is doing
# too many steps. Each step re-reads the whole context, so a long turn is the
# same tax as a large context, paid in a hurry -- measured at a median of 8 and
# a max of 23 calls per human turn on one orchestrator.
TURN_CALLS_WARN = int(os.environ.get("ORCH_TURN_CALLS_WARN", 12))
# Fan-out width past which a program is usually generating more intake than it
# can consume. Advisory only -- there is no safe universal cap.
FANOUT_WARN = int(os.environ.get("ORCH_FANOUT_WARN", 8))
# And the width past which `open` stops advising and refuses. An advisory is the
# right instrument for "this is getting expensive" and the wrong one for "this
# machine is about to fall over": the advisory is read by the one party it does
# not bind, since a lane is dispatched by an orchestrator that has already
# decided to dispatch it. The costs that matter here are not the orchestrator's
# context -- each live lane is a harness process, its MCP servers, a worktree
# for the filesystem watcher to walk, and a share of the per-tool-call hook
# traffic, none of which appear in any number this program prints.
# Derived from the warn threshold so that lowering one lowers both, and set
# above it so the advisory still has room to be an advisory first.
# Four build lanes are enough to keep an integrator busy.  More is an explicit
# exception, not an accidental default inherited from the warning threshold.
FANOUT_MAX = int(os.environ.get("ORCH_FANOUT_MAX", 4))
# Conditions for PROPOSING a front desk. Calibrated against seven recorded
# programs: the largest relay cluster was 8 in the one program where the human
# had visibly become the router, and <=5 in every other, so 6 separates them
# with room either side. The floor on total turns stops a three-message session
# from firing on a coincidence, and the dispatch floor keeps the suggestion away
# from programs too small to need a relay.
FRONTDESK_RELAY_TURNS = int(os.environ.get("ORCH_FRONTDESK_RELAY", 6))
FRONTDESK_MIN_TURNS = int(os.environ.get("ORCH_FRONTDESK_MIN_TURNS", 20))
FRONTDESK_DISPATCHES = int(os.environ.get("ORCH_FRONTDESK_DISPATCHES", 6))


# --------------------------------------------------------------------------- #
# the archetype catalogue: context-economy's model-options.json, never a copy
# --------------------------------------------------------------------------- #
#
# The archetype decides a lane's starting rung, effort and independence, and a
# rung decides which models may be spawned for it. Both answers come from the
# one catalogue `spend models` reads, found the same way `orch cost` finds
# spend.py. A second table here is how the copies drifted before.

_CATALOGUE: Any = None


def catalogue() -> Dict[str, Any]:
    global _CATALOGUE
    if _CATALOGUE is None:
        spend = _spend_module()
        _CATALOGUE = spend.load_model_options()
    return _CATALOGUE


def resolve_archetype(name: Any) -> Tuple[str, Dict[str, Any]]:
    archetypes = catalogue()["archetypes"]
    wanted = str(name or "").strip().lower().replace("_", "-")
    for canonical, policy in archetypes.items():
        if wanted == canonical or wanted in policy.get("aliases", []):
            return canonical, policy
    raise OrchError(
        "archetype %r is not in the catalogue. One of: %s.\n"
        "The archetype sets the lane's starting rung, effort and independence "
        "-- see the delegating-economically skill's references/rungs.md."
        % (name, ", ".join(sorted(archetypes))))


def effort_index(effort: Any) -> int:
    try:
        return EFFORT_LEVELS.index(str(effort or "").strip().lower())
    except ValueError:
        return -1


def rung_models(rung: str, exclude: Optional[List[str]] = None,
                availability: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """The catalogue's models for a rung, preferred first, minus excluded lineages."""
    spend = _spend_module()
    options = catalogue()
    excluded = set(exclude or [])
    rows = [row for row in options["models"]
            if rung in row.get("rungs", []) and spend.lineage_of(row) not in excluded]
    rows.sort(key=lambda row: spend._preference_rank(options, rung, row["id"]))
    resolved = [{"model": row["id"], "provider": row.get("provider"),
                 "lineage": spend.lineage_of(row)} for row in rows]
    if availability is not None:
        resolved, _ = model_availability.filter_rows(resolved, availability)
    return resolved


def archetype_position(name: str, policy: Dict[str, Any]) -> str:
    spend = _spend_module()
    try:
        return spend.archetype_position(name, policy)
    except spend.SpendError as exc:
        raise OrchError(str(exc))


def lane_models(rung: str, position: str, authors: List[str], waived: bool,
                availability: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """What a lane may spawn, in the order `spend models` ranks it."""
    return _spend_module().rank_models(
        catalogue(), rung, rung_models(rung, availability=availability),
        position, set(authors), waived)


def entry_models(entry: Dict[str, Any], rung: str, availability: Dict[str, Any]
                 ) -> Tuple[List[Dict[str, Any]], List[str]]:
    """An open entry re-resolved at another rung, keeping position and authors.

    Nothing usable is refused: an empty `resolved_models` reads to the spawn
    guard as "nothing to enforce", which would admit the author's own lineage.
    """
    resolved, notes = lane_models(
        rung, entry.get("position") or "primary",
        entry.get("author_lineages") or entry.get("exclude_lineages") or [],
        bool(entry.get("same_family_ok")), availability)
    if not resolved:
        raise OrchError(
            "%s cannot move to %s: no usable candidate there after lineage and "
            "local Claude availability policy. Choose another rung."
            % (entry["entry"], rung))
    return resolved, notes


def print_notes(notes: List[str]) -> None:
    for note in notes:
        print("note: %s" % note, file=sys.stderr)


def availability_for(repo: Optional[str]) -> Dict[str, Any]:
    """Read optional local policy; absence deliberately means no restriction."""
    return model_availability.policy(repo)


def availability_warning(rung: str, exclude: List[str],
                         availability: Dict[str, Any]) -> List[str]:
    """Human-readable dropped Claude candidates for `open` and escalation."""
    all_rows = rung_models(rung, exclude)
    _, dropped = model_availability.filter_rows(all_rows, availability)
    return ["%s (%s)" % (row["model"], reason) for row, reason in dropped]


def model_effort_option(model_id: str, effort: str) -> Optional[str]:
    """Concrete provider thinking option for a policy effort, if declared.

    Models without an `effort_options` map either expose no dial or deliberately
    leave it to their provider. A declared map must be complete: silently
    falling back to a provider default is exactly the drift this guards.
    """
    for row in catalogue()["models"]:
        if row.get("id") != model_id:
            continue
        options = row.get("effort_options")
        if not options:
            return None
        option = options.get(effort)
        if not isinstance(option, str) or not option.strip():
            raise OrchError(
                "catalogue model %s declares effort_options but has no option for %s"
                % (model_id, effort))
        return option
    return None


def resolved_thinking_options(models: List[Dict[str, Any]], effort: str) -> Dict[str, str]:
    """Concrete required thinking options, keyed by canonical candidate model."""
    return {row["model"]: option for row in models
            for option in [model_effort_option(row["model"], effort)]
            if option is not None}


def expected_thinking_option(entry: Dict[str, Any],
                             model_id: Optional[str]) -> Optional[str]:
    """Expected concrete option for this entry and selected canonical model."""
    if not model_id:
        return None
    persisted = entry.get("resolved_thinking_options") or {}
    if model_id in persisted:
        return persisted[model_id]
    # Entries created before the field existed remain enforceable when their
    # catalogue row declares a concrete option.
    return model_effort_option(model_id, str(entry.get("effort") or "default"))


def resolve_authors(args: argparse.Namespace, fields: Dict[str, Any],
                    waived: bool) -> List[str]:
    """The lineages that authored what a lane reviews, from whichever input names
    them: --author-family, then `author_family:`, then `reviews:` entries.

    Every `reviews:` entry must resolve, or one author would drop out silently;
    under the waiver the ones that do are enough. Entry ids repeat between
    programs, so this lane's own program is searched before the others, and
    every entry of that id found there counts.
    """
    spend = _spend_module()
    names = (spend.family_names(args.author_family)
             or spend.family_names(fields.get("author_family")))
    reviewed_ids = [] if names else spend.family_names(fields.get("reviews"))
    if reviewed_ids:
        repo_key = repo_identity(args.repo)[0]
        programs = [p["program"] for p in list_programs(repo_key)]
        own = args.program or (resolve_program(repo_key, None, args.repo)
                               if programs else None)

        def entries_named(entry_id: str, among: List[str]) -> List[Dict[str, Any]]:
            return [other for prog in among
                    for _, tdata in _read_all_trackers(repo_key, prog, True, "root")
                    for other in tdata["entries"] if other["entry"] == entry_id]

        for reviewed in reviewed_ids:
            found = (entries_named(reviewed, [p for p in programs if p == own])
                     or entries_named(reviewed, programs))
            spawned = [other["spawned_model"] for other in found
                       if other.get("spawned_model")]
            names += spawned
            if not spawned and not waived:
                raise OrchError(
                    "brief reviews %r, but no open entry by that id recorded a "
                    "spawned model. Name the author's family instead: "
                    "author_family: <family> (for example claude-opus)." % reviewed)
    return sorted(spend.author_lineages(catalogue(), names))


_CONTEXT_SUFFIX = re.compile(r"\[[^\]]*\]$")


def canonical_spawn_model(value: Any) -> Tuple[Optional[str], bool]:
    """(canonical id, long-context?) for a spawn's model string.

    Accepts a canonical id, a route name (`cursor/claude-4.6-sonnet`), and a
    Paseo `provider/model` pair (`claude/claude-opus-5-6`). A `[1m]`-style
    suffix is the long-context variant, reported separately because it is its
    own dial. An alias (`opus`) resolves to None: which model an alias names
    drifts, which is exactly the failure this guards.
    """
    text = str(value or "").strip()
    long_context = bool(_CONTEXT_SUFFIX.search(text))
    text = _CONTEXT_SUFFIX.sub("", text)
    registry = _spend_module().default_rates().registry
    for candidate in (text, text.split("/", 1)[-1]):
        resolved = registry.resolve_route_name(candidate)
        if resolved:
            return resolved[1], long_context
    return None, long_context


# The escalation's own fields. Evidence pointing at one of these is the claim
# citing itself: the reason, the evidence, the rung, the effort and the
# long-context flag are all set BY the escalation, so none of them can be the
# signal that justified it.
ESCALATION_SELF_FIELDS = frozenset(
    ("model_reason", "escalation_evidence", "model", "effort", "long_context"))


def check_evidence(value: Any, fields: Dict[str, Any], label: str) -> str:
    """An escalation's evidence, which must be checkable rather than prose.

    `field:<name>` -- a brief front matter field that must be non-empty (the
    brief *names* the subsystems a change spans); `entry:<id>` -- a lane whose
    outcome is the signal; otherwise a path that must exist (a report, a log).
    Nothing here can tell a reason written after the fact from one written
    before, but a pointer can be audited and a sentence cannot.
    """
    text = str(value or "").strip()
    if not text or is_placeholder(text):
        raise OrchError(
            "%s is required: field:<brief field>, entry:<id>, or a path to the "
            "report or log that shows the signal." % label)
    if text.startswith("field:"):
        name = text[len("field:"):].strip()
        if name.lower() in ESCALATION_SELF_FIELDS:
            raise OrchError(
                "%s points at brief field %r, which is the escalation's own "
                "claim. The evidence must point at something other than the "
                "claim itself: a brief field that names subsystems, dependent "
                "steps or targets, an entry:<id>, or a report or log path."
                % (label, name))
        got = fields.get(name)
        empty = (not got) or (isinstance(got, str) and is_placeholder(got))
        if empty:
            raise OrchError(
                "%s points at brief field %r, which is missing or empty. Name "
                "the subsystems, dependent steps or targets in the brief itself."
                % (label, name))
        return text
    if re.match(r"^entry:e\d+$", text):
        return text
    if not os.path.exists(os.path.expanduser(text)):
        raise OrchError(
            "%s %r is neither field:<name>, entry:<id>, nor an existing path."
            % (label, text))
    return os.path.abspath(os.path.expanduser(text))


def append_escalation(repo_key: str, program: str, record: Dict[str, Any]) -> None:
    records = load_escalations(repo_key, program)
    records.append(record)
    spath = escalations_path(repo_key, program)
    os.makedirs(os.path.dirname(spath), exist_ok=True)
    with open(spath, "w", encoding="utf-8") as fh:
        json.dump(records, fh, indent=2)
        fh.write("\n")


def carried_escalation(repo_key: str, program: str, brief_path: str,
                       field: str, wanted: str, order) -> Optional[Dict[str, Any]]:
    """A task-scope escalation for this brief that already covers `wanted`."""
    for rec in reversed(load_escalations(repo_key, program)):
        if rec.get("brief_path") != brief_path or rec.get("scope") != "task":
            continue
        got = rec.get(field)
        if got is not None and order(got) >= order(wanted):
            return rec
    return None


def load_rates(repo_key: Optional[str], program: Optional[str]) -> Any:
    """The shared table, with a program-local `rates.json` layered on top.

    ORCH_RATES and SPEND_RATES are both honoured by spend.py itself; the only
    thing added here is the per-program override, which is the one piece of rate
    handling that genuinely belongs to an orchestration program. It uses
    spend.py's format -- rows keyed by (route, canonical id) -- and a malformed
    one is an error rather than silently ignored.
    """
    spend = _spend_module()
    try:
        rates = spend.load_rates()
        if repo_key and program:
            path = os.path.join(program_dir(repo_key, program), "rates.json")
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
            except OSError:
                return rates
            except ValueError as exc:
                raise OrchError("%s is not JSON: %s" % (path, exc))
            return rates.with_overrides(data, path)
        return rates
    except spend.SpendError as exc:
        raise OrchError(str(exc))


def rate_for(model: str, rates: Any) -> Optional[Dict[str, Optional[float]]]:
    """Exact (route, canonical id) lookup in spend.py; None means unpriced."""
    return _spend_module().rate_for(model, rates)


def project_dir_for(cwd: str) -> Optional[str]:
    """The harness transcript directory for a working directory, if it exists."""
    base = os.path.join(os.path.expanduser("~"), ".claude", "projects")
    slug = re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(cwd))
    path = os.path.join(base, slug)
    return path if os.path.isdir(path) else None


def find_transcript(args: argparse.Namespace) -> Optional[str]:
    if getattr(args, "transcript", None):
        return args.transcript
    from_hook = hook_payload().get("transcript_path")
    if isinstance(from_hook, str) and os.path.isfile(os.path.expanduser(from_hook)):
        return os.path.expanduser(from_hook)
    pdir = project_dir_for(args.repo if os.path.isdir(args.repo) else ".")
    if not pdir:
        return None
    files = [os.path.join(pdir, f) for f in os.listdir(pdir) if f.endswith(".jsonl")]
    return max(files, key=os.path.getmtime) if files else None


# A human turn that is one of many near-identical messages is RELAY traffic:
# the human standing between two agents and forwarding pointers by hand. That is
# precisely what a front desk exists to absorb, and it is measurable with no
# model tokens -- normalise each human turn to its opening words with digits
# masked, then count the largest cluster. Substantive short asks ("add X to
# gitignore") do not cluster; "[track] T-025 is done. Run: ..." does.
RELAY_TEMPLATE_WORDS = int(os.environ.get("ORCH_RELAY_WORDS", 4))
# A routing pointer is short. Measured across three programs, the clustered
# human messages were 124-201 characters ("[track] T-015 was ruled resolved.
# Run: ...") while every genuine piece of human prose was unique -- human
# writing simply does not repeat its opening four words. The cap keeps a long
# clustered message, which cannot be a pointer, out of the numerator.
RELAY_MAX_CHARS = int(os.environ.get("ORCH_RELAY_MAX_CHARS", 600))


def _relay_template(text: str) -> str:
    masked = re.sub(r"\d+", "#", text.lower())
    words = re.sub(r"[^a-z#]+", " ", masked).split()
    return " ".join(words[:RELAY_TEMPLATE_WORDS])


def _human_turn_text(line: str) -> Optional[str]:
    """The human's own words from one transcript line, or None.

    Tool results are also `type: user` rows and outnumber real turns by more
    than ten to one, so they are rejected by substring before any JSON parse --
    this function runs on every line of a file that can reach hundreds of MB.
    """
    if '"type":"user"' not in line and '"type": "user"' not in line:
        return None
    if '"toolUseResult"' in line:
        return None
    try:
        row = json.loads(line)
    except ValueError:
        return None
    if row.get("type") != "user" or row.get("isMeta"):
        return None
    content = (row.get("message") or {}).get("content")
    if isinstance(content, list):
        if any(isinstance(c, dict) and c.get("type") == "tool_result"
               for c in content):
            return None
        text = " ".join(c.get("text", "") for c in content
                        if isinstance(c, dict))
    elif isinstance(content, str):
        text = content
    else:
        return None
    text = text.strip()
    if not text:
        return None
    # Not the human speaking. Anything in an angle-bracket envelope is injected
    # by the harness or the substrate -- slash-command echoes, system reminders,
    # `<paseo-system>` schedule firings, `<task-notification>` completions -- and
    # an interrupt artifact is not a message at all. All of these cluster
    # perfectly, so leaving them in would forge the very signal being measured,
    # and none of them is work a front desk could absorb: they are the
    # orchestrator's own event feed, not the human acting as a router.
    if text.startswith("<") or text.startswith("[Request interrupted"):
        return None
    return text


def read_usage(path: str, rates: Any) -> Dict[str, Any]:
    """Summarise a transcript, adding the relay/human-turn counts orch reports.

    The pricing loop -- requestId dedup, the 5m/1h cache-write split, per-call
    rates -- lives in `spend.py` and is called, not copied. It was copied once,
    and the copy silently kept pricing 1h cache writes at the 5m rate after
    spend.py was fixed. Anything true of a transcript in general belongs there;
    only the relay analysis below is orchestration's.
    """
    counts = {"human_turns": 0, "turn_calls": 0}
    turn_shapes: Dict[str, int] = {}
    seen_requests: Set[str] = set()
    not_model_calls = _spend_module().pricing_module().NOT_MODEL_CALLS

    def observe(line: str) -> None:
        turn = _human_turn_text(line)
        if turn is not None:
            counts["human_turns"] += 1
            counts["turn_calls"] = 0
            if len(turn) <= RELAY_MAX_CHARS:
                shape = _relay_template(turn)
                turn_shapes[shape] = turn_shapes.get(shape, 0) + 1
        # A model call is an assistant line with a new requestId, counted the
        # same way spend.py counts steps -- one response spans several lines.
        # The pricing itself stays in spend.py; only the per-turn tally is
        # orchestration's.
        if '"usage"' not in line:
            return
        try:
            row = json.loads(line)
        except ValueError:
            return
        if row.get("type") != "assistant":
            return
        message = row.get("message") or {}
        if not (message.get("usage") or {}):
            return
        if (message.get("model") or "") in not_model_calls:
            return
        request_id = row.get("requestId") or message.get("id")
        if request_id:
            if request_id in seen_requests:
                return
            seen_requests.add(request_id)
        counts["turn_calls"] += 1

    usage = _spend_module().read_usage(path, rates, on_line=observe)
    if not usage:
        return {}
    usage["human_turns"] = counts["human_turns"]
    usage["relay_turns"] = max(turn_shapes.values()) if turn_shapes else 0
    usage["turn_calls"] = counts["turn_calls"]
    return usage


def budget_path(repo_key: str, program: str) -> str:
    return os.path.join(program_dir(repo_key, program), "budget.json")


def load_budget(repo_key: str, program: str) -> Dict[str, Any]:
    try:
        with open(budget_path(repo_key, program), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def cost_advisories(usage: Dict[str, Any], budget: Dict[str, Any],
                    open_entries: int) -> List[str]:
    """Only things worth interrupting for, and each with the action attached."""
    out = []
    context = usage.get("context", 0)
    per_step = usage.get("cost_per_step", 0.0)
    if context >= CONTEXT_URGENT:
        out.append(
            "CONTEXT %dK — every further model call costs about $%.2f, and a "
            "typical turn is a dozen calls. Compact now: end this turn at a "
            "seam. On Paseo the orch-inbox plugin sends `/compact` with the "
            "orchestrator prompt (`orch compaction prompt`) when the turn "
            "ends; elsewhere, ask the human to run it. Lanes keep running. "
            "Measured: the same work runs ~5x cheaper at a low context."
            % (context // 1000, per_step)
        )
    elif context >= CONTEXT_WARN:
        out.append(
            "CONTEXT %dK — at about $%.2f per model call and rising. Stop "
            "reading anything large into this session; delegate reads and keep "
            "only conclusions. Compaction comes at the next quiet turn end."
            % (context // 1000, per_step)
        )
    turn_calls = usage.get("turn_calls", 0)
    if turn_calls >= TURN_CALLS_WARN:
        out.append(
            "STEPS %d model calls this turn at %dK context, ≈$%.2f per call. "
            "Batch independent tool calls into one step; hand reads and "
            "searches to a worker or subagent and keep only the conclusion; "
            "stop polling."
            % (turn_calls, context // 1000, per_step)
        )
    limit = budget.get("limit")
    if isinstance(limit, (int, float)) and limit > 0:
        spent = usage.get("cost", 0.0)
        if spent >= limit:
            out.append("BUDGET — about $%.0f spent against a $%.0f limit for this "
                       "session. Say so plainly and let the human decide whether "
                       "to continue." % (spent, limit))
        elif spent >= 0.75 * limit:
            out.append("BUDGET — about $%.0f of $%.0f used." % (spent, limit))
    if open_entries >= FANOUT_WARN:
        out.append(
            "FAN-OUT %d open lanes — each one returns a report you must "
            "read, and intake is what grows this context. Land and close what "
            "is finished before dispatching more." % open_entries
        )
    return out


def transcripts_path(repo_key: str, program: str) -> str:
    return os.path.join(program_dir(repo_key, program), "transcripts.json")


def _load_json(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_json(path: str, data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def record_transcript(repo_key: str, program: str, target: str, path: str) -> None:
    """Remember which transcript belongs to which inbox target.

    Written by the agent itself from its own hook payload, so a front desk can
    later ask `orch cost --for root` about the backend without either of them
    knowing the other's session id -- a mapping the substrate does not expose.
    """
    tpath = transcripts_path(repo_key, program)
    data = _load_json(tpath)
    if data.get(target) == path:
        return
    data[target] = path
    _save_json(tpath, data)


def cmd_cost(args: argparse.Namespace) -> int:
    quiet = args.format == "hook"
    if quiet and args.repo == ".":
        args.repo = _hook_cwd() or args.repo
    try:
        repo_key, _, _ = repo_identity(args.repo)
        program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    except OrchError:
        if quiet:
            return 0
        repo_key, program = None, None
    rates = load_rates(repo_key, program)
    if getattr(args, "for_target", None):
        if not (repo_key and program):
            raise OrchError("--for needs a repository with a program")
        known = _load_json(transcripts_path(repo_key, program)).get(args.for_target)
        if not known:
            raise OrchError(
                "no transcript recorded for %r yet. The target records its own "
                "transcript the first time its turn-end hook runs." % args.for_target
            )
        args.transcript = known
    path = find_transcript(args)
    if quiet and path and repo_key and program:
        try:
            _, target = resolve_target(args, repo_key)
        except OrchError:
            target = None
        if target:
            record_transcript(repo_key, program, target, path)
    if not path:
        if quiet:
            return 0
        raise OrchError("no transcript found; pass --transcript")
    usage = read_usage(path, rates)
    if not usage:
        if quiet:
            return 0
        raise OrchError("no model calls found in %s" % path)

    # The status line must never read a transcript itself, so the read that just
    # happened is written down for it. Best effort: a failed cache write is not
    # worth failing a cost report over.
    if repo_key and program:
        try:
            _, snapshot_target = resolve_target(args, repo_key)
            if snapshot_target:
                record_cost_usage(repo_key, program, snapshot_target, usage)
        except (OrchError, OSError):
            pass

    open_entries = 0
    budget: Dict[str, Any] = {}
    if repo_key and program:
        budget = load_budget(repo_key, program)
        try:
            for _, data in _read_all_trackers(repo_key, program, True, "root"):
                open_entries += len(data.get("entries", []))
        except OrchError:
            pass

    advisories = cost_advisories(usage, budget, open_entries)
    if repo_key and program:
        stale = rotation_advisory(load_rotation(repo_key, program))
        if stale:
            advisories.insert(0, stale)
        desk = frontdesk_advisory(repo_key, program, usage, open_entries)
        if desk:
            advisories.append(desk)
        spent = _compaction_exhausted_advisory(repo_key, program, path)
        if spent:
            advisories.append(spent)

    if args.format == "json":
        print(json.dumps({**usage, "advisories": advisories,
                          "open_entries": open_entries}, indent=2))
        return 0

    if quiet:
        if not advisories or not _should_warn(repo_key, program, usage,
                                              advisories, session=path):
            return 0
        unpriced = sum(row["calls"] for row in (usage.get("unpriced") or {}).values())
        text = ("COST — $%.0f this session%s, ~$%.2f per model call at %dK "
                "context.\n\n%s\n" % (usage["cost"],
                                      " (excludes %d unpriced calls)" % unpriced
                                      if unpriced else "",
                                      usage["cost_per_step"],
                                      usage["context"] // 1000,
                                      "\n\n".join(advisories)))
        _mark_frontdesk_suggested(repo_key, program, advisories)
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "Stop", "additionalContext": text}}))
        return 0

    t = usage["tokens"]
    print("transcript   %s" % usage["transcript"])
    print("model calls  %d" % usage["steps"])
    print("context now  %dK tokens" % (usage["context"] // 1000))
    print("tokens       in %s · out %s · cache write %s (5m) + %s (1h) · "
          "cache read %s"
          % tuple("{:,}".format(t[k]) for k in
                  ("in", "out", "cache_write", "cache_write_1h",
                   "cache_read")))
    print("cost (est)   $%.2f total · $%.2f per model call (last 25)"
          % (usage["cost"], usage["cost_per_step"]))
    print("cost share   %s" % " · ".join(
        "%s %.0f%%" % (k.replace("_", " "), v * 100)
        for k, v in sorted(usage["shares"].items(), key=lambda x: -x[1])))
    for line in _spend_module().unpriced_lines(usage):
        print(line)
    if open_entries:
        print("open work    %d dispatches" % open_entries)
    if budget.get("limit"):
        print("budget       $%s" % budget["limit"])
    _mark_frontdesk_suggested(repo_key, program, advisories)
    for line in advisories:
        print("\n! %s" % line)
    if not advisories:
        print("\nno advisories: context and fan-out are within thresholds.")
    return 0


def _compaction_exhausted_advisory(repo_key: str, program: str,
                                   session: str) -> Optional[str]:
    """The advisory for a turn-end compaction that notifications keep cancelling.

    Reads the marker first: the transcript scan is only worth doing for a
    session that has already used up its attempts.
    """
    requested = _load_json(os.path.join(program_dir(repo_key, program),
                                        "compact-requested.json"))
    if (requested.get("session") != session
            or int(requested.get("attempts") or 0) < COMPACT_MAX_ATTEMPTS):
        return None
    scan = scan_compaction(session)
    spent = compaction_exhausted(scan, requested, session, time.time()) if scan else 0
    if not spent:
        return None
    return ("COMPACTION interrupted %d times by lane notifications; compact at "
            "a quiet moment or let lanes finish." % spent)


def _should_warn(repo_key: Optional[str], program: Optional[str],
                 usage: Dict[str, Any], advisories: List[str],
                 session: str = "") -> bool:
    """Warn when something new is true, or when it got materially worse.

    A hook that repeats itself gets switched off, and then it is worth nothing
    at the moment it would have mattered. The signature is the *set* of
    advisory kinds, so a newly-blown budget still speaks even if a context
    warning already fired at this level.

    "New" is judged per session, and a compaction starts the climb over: the
    record is per program, so a rotated-in successor otherwise inherits its
    predecessor's high-water mark, and a compacted session never warns again
    until it passes 1.5x the context it compacted from.
    """
    if not repo_key or not program:
        return True
    path = os.path.join(program_dir(repo_key, program), "cost-warned.json")
    context = usage.get("context", 0)
    signature = "|".join(sorted(a.split(" ")[0] for a in advisories))
    if context >= CONTEXT_URGENT:
        signature += "|urgent"
    try:
        with open(path, "r", encoding="utf-8") as fh:
            prior = json.load(fh)
    except (OSError, ValueError):
        prior = {}
    last_context = (prior.get("context", 0)
                    if prior.get("session", "") == session else 0)
    if (last_context and prior.get("signature") == signature
            and last_context <= context < last_context * 1.5):
        return False
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"signature": signature, "context": context,
                       "session": session, "at": _now()}, fh)
    except OSError:
        pass
    return True


def cmd_budget(args: argparse.Namespace) -> int:
    repo_key, _, _ = repo_identity(args.repo)
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    path = budget_path(repo_key, program)
    if args.limit is None:
        data = load_budget(repo_key, program)
        state = program_budget_state(repo_key, program)
        print("budget for %s: %s · measured $%.2f · live reservations $%.2f"
              % (program,
                 ("$%s" % data["limit"]) if data.get("limit") else "none set",
                 state["measured"], state["reserved"]))
        return 0
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"limit": args.limit, "at": _now()}, fh)
        fh.write("\n")
    print("budget for %s set to $%s" % (program, args.limit))
    return 0


# --------------------------------------------------------------------------- #
# model escalation -- the escape hatch, and the evidence it leaves behind
# --------------------------------------------------------------------------- #
#
# Starting every lane low is only defensible if raising one is cheap, so this is
# the other half of WORKER_MODEL_DEFAULT. `RETUNE` already changes a running
# worker's model without touching its instructions, which means the cost of
# guessing too low is one adjustment while the cost of guessing too high is paid
# on every dispatch.
#
# The reason is mandatory, and the record outlives the entry. Those two choices
# are the entire point. An escalation with no reason is indistinguishable from a
# hunch, and a hunch cannot be checked later; a reason that dies with the
# tracker at `close` teaches nothing about the *next* program. Kept, the log
# answers the only question that matters here -- which archetypes actually earn
# the higher rung -- with counts instead of impressions. It is the one fact in
# this file that is genuinely not re-derivable: the tracker is deleted by
# design, and no transcript records why a human raised a dial.

def escalations_path(repo_key: str, program: str) -> str:
    return os.path.join(program_dir(repo_key, program), "escalations.json")


def load_escalations(repo_key: str, program: str) -> List[Dict[str, Any]]:
    try:
        with open(escalations_path(repo_key, program), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def cmd_escalate(args: argparse.Namespace) -> int:
    repo_key, _, _ = repo_identity(args.repo)
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))

    if args.log:
        records = load_escalations(repo_key, program)
        if args.json:
            print(json.dumps(records, indent=2))
            return 0
        if not records:
            print("no escalations recorded for %s.\n"
                  "That is the expected state, and it is also the evidence: "
                  "every lane so far has held at the rung it started on."
                  % program)
            return 0
        by_archetype: Dict[str, List[Dict[str, Any]]] = {}
        for rec in records:
            by_archetype.setdefault(rec.get("archetype") or "(unrecorded)", []).append(rec)
        print("%d escalation%s recorded for %s — which archetypes earned a "
              "higher rung:" % (len(records), "" if len(records) == 1 else "s",
                                program))
        for archetype in sorted(by_archetype, key=lambda a: -len(by_archetype[a])):
            group = by_archetype[archetype]
            print("\n  %s — %d" % (archetype, len(group)))
            for rec in group:
                print("    %s  %s -> %s  %-7s %s%s"
                      % (str(rec.get("at", ""))[:10], rec.get("from", "?"),
                         rec.get("to", "?"),
                         ("open" if rec.get("at_open") else rec.get("scope") or "-"),
                         rec.get("reason", ""),
                         ("  [%s]" % rec["evidence"]) if rec.get("evidence") else ""))
        print("\nAn archetype that escalates every time is a wrong default, not "
              "a run of bad luck. Fix its row in the catalogue (rungs.md and "
              "model-options.json).")
        return 0

    if not args.entry:
        raise OrchError("name an entry to escalate, or pass --log to read the "
                        "record")
    if not (args.to or args.effort or args.long_context):
        raise OrchError("say what to raise: --to <rung> (one of %s), --effort "
                        "<level>, and/or --long-context"
                        % ", ".join(MODEL_RUNGS))
    target = args.to.strip().lower() if args.to else None
    if target is not None:
        reject_default_rung(target, "--to")
        if rung_index(target) < 0:
            raise OrchError("--to must be one of %s. Got %r."
                            % (", ".join(MODEL_RUNGS), args.to))
    effort = args.effort.strip().lower() if args.effort else None
    if effort is not None and effort_index(effort) < 0:
        raise OrchError("--effort must be one of %s." % ", ".join(EFFORT_LEVELS))
    reason = (args.reason or "").strip()
    if not reason or is_placeholder(reason):
        raise OrchError(
            "--reason is required, and it is not paperwork. Escalate on an "
            "observed signal -- the archetype's failure signature in the "
            "catalogue (rungs.md), a refuted premise, a worker that says it "
            "cannot make its guard go red -- never on a hunch that the task "
            "feels hard.\nThe reasons are the only evidence that ever corrects "
            "a rung default; `orch escalate --log` is where they are read back.")
    if args.scope not in ESCALATION_SCOPES:
        raise OrchError(
            "--scope is required: `task` when the signal is about the work (it "
            "spans subsystems; a fresh lane from this brief keeps the rung) or "
            "`attempt` when it is about one weak pass (a fresh lane restarts at "
            "the archetype's rung).")

    path = tracker_path(repo_key, program, args.tracker)
    data = load_tracker(path)
    entry = find_entry(data, args.entry)
    brief = entry.get("brief_path")
    fields = parse_front_matter(brief) if brief and os.path.exists(brief) else {}
    evidence = check_evidence(args.evidence, fields, "--evidence")
    current = entry.get("model") or WORKER_MODEL_DEFAULT
    current_effort = entry.get("effort")

    if target is not None and rung_index(target) <= stored_rung_index(current):
        raise OrchError(
            "%s is already on %r, which is not below %r. `escalate` only ever "
            "raises -- it is the escape hatch, not the model field.\n"
            "To correct a mis-recorded rung use `orch update %s --model %s`."
            % (entry["entry"], display_rung(current), target, entry["entry"], target))
    if effort is not None and effort_index(effort) <= effort_index(current_effort):
        raise OrchError("%s effort is already %r; `escalate` only raises."
                        % (entry["entry"], current_effort))

    changes = []
    if target is not None:
        entry["model"] = target
        if entry.get("resolved_models") is not None:
            resolved, notes = entry_models(entry, target, availability_for(args.repo))
            entry["resolved_models"] = [row["model"] for row in resolved]
            print_notes(notes)
        changes.append("%s -> %s" % (current, target))
    if effort is not None:
        entry["effort"] = effort
        changes.append("effort %s -> %s" % (current_effort, effort))
    if entry.get("resolved_models") is not None:
        entry["resolved_thinking_options"] = resolved_thinking_options(
            [{"model": model_id} for model_id in entry["resolved_models"]],
            str(entry.get("effort") or "default"))
    if args.long_context:
        entry["long_context"] = True
        changes.append("long context")
    entry["model_reason"] = reason
    entry["notes"].append({"at": _now(), "note": "escalated %s (%s): %s"
                           % (", ".join(changes), args.scope, reason)})
    entry["updated_at"] = _now()
    save_tracker(path, data)

    append_escalation(repo_key, program, {
        "at": _now(),
        "entry": entry["entry"],
        "title": entry.get("title"),
        "archetype": entry.get("archetype"),
        "brief_path": brief,
        "scope": args.scope,
        "from": current,
        "to": target or current,
        "effort_from": current_effort,
        "effort": effort or current_effort,
        "long_context": True if args.long_context else None,
        "reason": reason,
        "evidence": evidence,
    })

    print("%s escalated %s (%s)" % (entry["entry"], ", ".join(changes), args.scope))
    thinking = entry.get("resolved_thinking_options") or {}
    print("Recorded. Now RETUNE the running agent to one of: %s%s -- this wrote "
          "down the decision, it did not reach the worker, and the spawn guard "
          "refuses any other model. A tracker that says %s while the agent still "
          "runs on %s is worse than one that said nothing."
          % (", ".join(entry.get("resolved_models") or ["the %s rung" % entry["model"]]),
             (" with thinkingOptionId " + ", ".join(
                 "%s=%s" % pair for pair in sorted(thinking.items()))) if thinking else "",
             entry["model"], current), file=sys.stderr)
    return 0


# --------------------------------------------------------------------------- #
# resume: re-derive orchestration state after compaction or resume
# --------------------------------------------------------------------------- #
#
# Compaction is the cheapest rotation there is -- measured, the per-call price
# fell 5.9x when it fired -- and the only thing wrong with it is that the summary
# is a *recollection* of state. Nothing here needs recollecting: the tracker,
# the inbox and the plan document are on disk. This command prints them, so the
# fresh context starts from the source of truth rather than from a paraphrase.

def frontdesk_path(repo_key: str, program: str) -> str:
    return os.path.join(program_dir(repo_key, program), "frontdesk.json")


def render_resume(repo_key: str, program: str, args: argparse.Namespace) -> str:
    lines = ["ORCHESTRATION STATE — re-derived from disk, not from memory."]
    tracker_id = getattr(args, "tracker", None) or "root"
    try:
        _, data = _read_all_trackers(repo_key, program, False, tracker_id)[0]
    except (OrchError, IndexError):
        data = None
    if data is None:
        lines.append("program %r has no tracker %r yet." % (program, tracker_id))
    else:
        lines.append("program %s · tracker %s · plan %s"
                     % (program, data["tracker_id"], data.get("plan_doc") or "none"))
        entries = data.get("entries", [])
        lines.append("open dispatches: %d" % len(entries))
        for entry in entries:
            lines.append("  " + entry_summary(
                entry, status_text(entry, repo_key, program, data["tracker_id"])))
    level = policy_level(repo_key, program)
    if level != "off":
        lines.append("policy: %s" % level)
    summary = audit_summary(repo_key, program)
    if summary:
        lines.append(summary)
    lines.extend(exception_block(repo_key, program))
    try:
        inbox_program, target = resolve_target(args, repo_key)
    except OrchError:
        inbox_program, target = None, None
    if target:
        log, cursor = inbox_paths(repo_key, inbox_program or program, target)
        pending, _ = _read_pending(log, cursor)
        lines.append("inbox `%s`: %s" % (
            target, ("%d pending — run `orch inbox drain`" % len(pending))
            if pending else "empty"))
    else:
        lines.append("inbox: none claimed for this worktree — run `orch inbox claim --as root`")
    rotation = load_rotation(repo_key, program)
    if rotation.get("state") in ("pending", "claimed"):
        old = rotation.get("from") or {}
        lines.append("ROTATION %s — replacing %r (agent %s). Handoff note: %s"
                     % (rotation["state"], old.get("handle"),
                        (old.get("agent_id") or "-")[:8],
                        rotation.get("handoff")))
        lines.append("  outstanding: %s"
                     % ("`orch rotate claim`, then CLOSE the predecessor, then "
                        "`orch rotate complete --alive <ids>`"
                        if rotation["state"] == "pending"
                        else "CLOSE the predecessor, then `orch rotate complete "
                             "--alive <ids>`"))
    wake = load_wake(repo_key, program)
    if wake["wakes"]:
        refs = open_entry_refs(repo_key, program)
        lines.append("wakes registered: %d — each fires into YOUR session; "
                     "delete any with nothing left to insure"
                     % len(wake["wakes"]))
        for item in sorted(wake["wakes"].values(), key=lambda w: w.get("id") or ""):
            lines.append("  " + _wake_render(item, refs))
    if wake.get("idle_ticks"):
        lines.append("idle ticks: %d consecutive turn ends with nothing running"
                     % wake["idle_ticks"])
    cmp_rec = _load_json(compaction_path(repo_key, program))
    if cmp_rec.get("floor"):
        lines.append("context floor %dK · this program should launch with "
                     "CLAUDE_CODE_AUTO_COMPACT_WINDOW=%d"
                     % (int(cmp_rec["floor"]) // 1000, cmp_rec.get("window") or 0))
    fd = _load_json(frontdesk_path(repo_key, program))
    if fd.get("target"):
        lines.append("front desk: `%s` — human input arrives through it; answer it "
                     "via `orch inbox send --to %s`" % (fd["target"], fd["target"]))
    lines.append("")
    lines.append("Before acting: reload the orchestrating skill, then reconcile "
                 "liveness against the substrate (tracker → substrate → OS). The "
                 "roster above is recorded intent, not proof of life.")
    return "\n".join(lines) + "\n"


def cmd_resume(args: argparse.Namespace) -> int:
    quiet = args.format == "hook"
    if quiet and args.repo == ".":
        args.repo = _hook_cwd() or args.repo
    try:
        repo_key, _, _ = repo_identity(args.repo)
        programs = list_programs(repo_key)
        if not programs:
            # Nothing was ever orchestrated here; a hook must say nothing.
            if quiet:
                return 0
            raise OrchError("no programs for this repo")
        program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    except OrchError:
        if quiet:
            return 0
        raise
    text = render_resume(repo_key, program, args)
    if quiet:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "SessionStart", "additionalContext": text}}))
    else:
        print(text, end="")
    return 0


# --------------------------------------------------------------------------- #
# model check: is a resumed session still on a current model?
# --------------------------------------------------------------------------- #
#
# A session resumed days later re-reads its whole context cold, and a model
# the catalogue has superseded is a call at the old tier's price for the rest
# of the program. Both are cheaper to fix at the seam -- before the first call
# of the resumed session -- than after.

def last_assistant_model(path: str) -> Optional[Tuple[str, str, int]]:
    """(model, timestamp, context) of the transcript's most recent assistant
    message, or None when it has none. `<synthetic>` lines are not model calls
    and are skipped, as in spend.py."""
    last = None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"usage"' not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("type") != "assistant":
                    continue
                message = row.get("message") or {}
                model = message.get("model") or ""
                if not model or model in _spend_module().pricing_module().NOT_MODEL_CALLS:
                    continue
                usage = message.get("usage") or {}
                if not usage:
                    continue
                context = ((usage.get("input_tokens") or 0)
                           + (usage.get("cache_creation_input_tokens") or 0)
                           + (usage.get("cache_read_input_tokens") or 0))
                last = (model, row.get("timestamp") or "", context)
    except OSError:
        return None
    return last


def superseded_by(canonical: str) -> Optional[str]:
    """The preferred same-family sibling for a model the catalogue superseded.

    A row's `superseded_by` names it outright. Otherwise, for any rung the
    model holds, if the rung's preferences name a model of the same family and
    this model is not itself preferred, the catalogue has moved on -- the
    preferred sibling is the first same-family entry.
    """
    options = catalogue()
    row = next((r for r in options["models"] if r.get("id") == canonical), None)
    if row is None:
        return None
    if row.get("superseded_by"):
        return str(row["superseded_by"])
    family = str(row.get("family") or "").lower()
    for rung in row.get("rungs", []):
        preferred = options.get("preferences", {}).get(rung, [])
        if canonical in preferred:
            continue
        for sibling in preferred:
            srow = next((r for r in options["models"]
                         if r.get("id") == sibling), None)
            if srow and str(srow.get("family") or "").lower() == family:
                return sibling
    return None


def _age_text(seconds: float) -> str:
    if seconds >= 86400:
        return "%.0f days" % (seconds / 86400)
    return "%.1f hours" % (seconds / 3600)


def model_check_advisory(found: Tuple[str, str, int]) -> Optional[str]:
    """Why a resumed session should not continue on its current model, or None.

    A model the catalogue has superseded, or one it does not know at all, is a
    reason to start fresh; a cache that went cold while the session was idle
    is a reason on top of either -- every call until it rewarms re-writes the
    whole context at the 1h-write rate.
    """
    model, timestamp, context = found
    canonical, _ = canonical_spawn_model(model)
    options = catalogue()
    known = bool(canonical) and any(
        r.get("id") == canonical for r in options["models"])
    if known:
        sibling = superseded_by(canonical)
        if not sibling:
            return None
        text = (
            "MODEL — this session is on %s, which the catalogue has "
            "superseded: the same family is preferred as %s. Start a fresh "
            "agent on %s with a handoff note instead of continuing this one "
            "(references/rotation.md)." % (model, sibling, sibling)
        )
    else:
        text = (
            "MODEL — this session is on %s, which is not in the model "
            "catalogue, so it cannot be checked for supersession. Confirm the "
            "model is current before continuing a long program; if it is not, "
            "start a fresh agent on the current model with a handoff note "
            "(references/rotation.md)." % model
        )
    if timestamp:
        try:
            last_at = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except ValueError:
            last_at = None
        if last_at is not None:
            if last_at.tzinfo is None:
                last_at = last_at.replace(tzinfo=timezone.utc)
            age = datetime.now(timezone.utc) - last_at
            if age.total_seconds() > 3600:
                text += (
                    " The cache is cold: the last call was %s ago, so every "
                    "call until it rewarms re-writes the whole context at the "
                    "1h-write rate (~2x input price); the last context was "
                    "%dK." % (_age_text(age.total_seconds()), context // 1000)
                )
    return text


def cmd_model_check(args: argparse.Namespace) -> int:
    quiet = args.format == "hook"
    if quiet and args.repo == ".":
        args.repo = _hook_cwd() or args.repo
    if quiet:
        source = hook_payload().get("source")
        if source is not None and source != "resume":
            return 0
    try:
        path = find_transcript(args)
        if not path:
            if quiet:
                return 0
            raise OrchError("no transcript found; pass --transcript")
        found = last_assistant_model(path)
        if not found:
            if quiet:
                return 0
            raise OrchError("no assistant model found in %s" % path)
        advisory = model_check_advisory(found)
    except OrchError:
        if quiet:
            return 0
        raise
    if quiet:
        if not advisory:
            return 0
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": advisory + "\n"}}))
        return 0
    if advisory:
        print(advisory)
    else:
        print("model        %s is current in the catalogue" % found[0])
    return 0


def cmd_models_check(args: argparse.Namespace) -> int:
    """Report local Claude policy drift without requiring any sibling checkout."""
    current = availability_for(args.repo)
    options = catalogue()
    recommended = []
    for rung, ids in options.get("preferences", {}).items():
        for model_id in ids:
            row = next((row for row in options["models"] if row["id"] == model_id), {})
            if row.get("provider") == "anthropic":
                ok, reason = model_availability.allowed(model_id, current)
                if not ok:
                    recommended.append((rung, model_id, reason))
    catalogue_ids = {row["id"] for row in options["models"]}
    configured = (current["available"] or []) + (current["paseo"] or [])
    unknown = sorted({model_id for model_id in configured
                      if model_id.startswith("claude-") and model_id not in catalogue_ids})
    if recommended:
        for rung, model_id, reason in recommended:
            print("disallowed recommendation: %s %s (%s)" % (rung, model_id, reason))
    else:
        print("all recommended Claude models are allowed")
    if unknown:
        for model_id in unknown:
            print("allowed model absent from catalogue: %s" % model_id)
    else:
        print("all configured Claude model IDs have catalogue rows")
    return 1 if recommended else 0


def _frontdesk_marker(repo_key: str, program: str) -> str:
    return os.path.join(program_dir(repo_key, program), "frontdesk-suggested.json")


def frontdesk_advisory(repo_key: str, program: str, usage: Dict[str, Any],
                       dispatches: int) -> Optional[str]:
    """Propose a front desk once the human has become the router.

    Every other threshold in this skill is enforced here rather than described
    in prose, and this one was the exception: the trigger existed only as a
    paragraph in `SKILL.md`, so across ten recorded programs a front desk was
    never once proposed. This is that paragraph made measurable.

    Pure -- it reads state but writes none, so a caller that decides not to
    emit does not burn the one proposal. `_mark_frontdesk_suggested` does that.
    """
    if _load_json(frontdesk_path(repo_key, program)).get("target"):
        return None            # already has one
    if _load_json(_frontdesk_marker(repo_key, program)):
        return None            # already proposed once
    relay = usage.get("relay_turns", 0)
    turns = usage.get("human_turns", 0)
    if (relay < FRONTDESK_RELAY_TURNS or turns < FRONTDESK_MIN_TURNS
            or dispatches < FRONTDESK_DISPATCHES):
        return None
    return (
        "FRONT-DESK — %d of the human's %d turns in this session are "
        "near-identical routing messages, and %d dispatches are open. They are "
        "acting as your router, which is work an agent can do. Offer a front "
        "desk: a cheap agent that owns the human's inbox, answers status from "
        "the tracker and the plan document, and queues only decisions for you. "
        "Propose it and let them choose — then `orch frontdesk --set <handle>`. "
        "Procedure: references/frontdesk.md."
        % (relay, turns, dispatches)
    )


def _mark_frontdesk_suggested(repo_key: Optional[str], program: Optional[str],
                              advisories: List[str]) -> None:
    """Spend the one proposal, at the moment it is actually shown.

    At most once per program, deliberately. An unwanted front desk suggestion
    is expensive -- it asks the human to authorise a whole additional agent --
    so a declined proposal must not return every turn. The other advisories
    restate a condition that is still true; this one asks for a decision the
    human may have already made.
    """
    if not repo_key or not program:
        return
    if not any(a.startswith("FRONT-DESK") for a in advisories):
        return
    try:
        _save_json(_frontdesk_marker(repo_key, program), {"at": _now()})
    except OSError:
        pass


def cmd_frontdesk(args: argparse.Namespace) -> int:
    repo_key, _, _ = repo_identity(args.repo)
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    path = frontdesk_path(repo_key, program)
    if args.clear:
        if os.path.exists(path):
            os.unlink(path)
        print("front desk cleared for %s" % program)
        return 0
    if not args.target:
        data = _load_json(path)
        print("front desk for %s: %s" % (program, data.get("target") or "none"))
        return 0
    _save_json(path, {"target": args.target, "agent_id": args.agent_id,
                      "at": _now()})
    print("front desk for %s is `%s`" % (program, args.target))
    return 0


# --------------------------------------------------------------------------- #
# guard: say so at the moment a large tool input becomes permanent context
# --------------------------------------------------------------------------- #

GUARD_BYTES = int(os.environ.get("ORCH_GUARD_BYTES", 6000))
GUARD_COOLDOWN_S = int(os.environ.get("ORCH_GUARD_COOLDOWN", 600))
# A document written inline through a shell heredoc gets its own, much lower
# floor. Measured over one program's 42 heredoc-authored briefs: median 4.4KB,
# min 1.4KB, 220KB in total, and 32 of the 42 sat UNDER GUARD_BYTES -- so the
# byte floor that is right for an arbitrary large tool input let three quarters
# of the single largest self-inflicted context item through. The shape is the
# signal here, not the size: `cat > brief.md <<EOF` is a document being
# authored by the orchestrator no matter how long it runs.
GUARD_HEREDOC_BYTES = int(os.environ.get("ORCH_GUARD_HEREDOC_BYTES", 1200))
_DOC_HEREDOC_RE = re.compile(
    r"""(?:^|[;&|]|\bthen\b|\bdo\b)\s*(?:cat\s*>>?|tee\s*-?a?)\s*"""
    r"""[^\s;&|<>]+\.(?:md|markdown|mdx)["']?\s*<<""",
    re.IGNORECASE | re.MULTILINE)


def _is_doc_heredoc(name: str, tool_input: Dict[str, Any]) -> bool:
    """Is this Bash call authoring a markdown document inline?"""
    if name != "Bash":
        return False
    return bool(_DOC_HEREDOC_RE.search(str(tool_input.get("command", ""))))


def _tool_input_size(name: str, tool_input: Dict[str, Any]) -> int:
    if name == "Bash":
        return len(str(tool_input.get("command", "")))
    if name == "Write":
        return len(str(tool_input.get("content", "")))
    if name in ("Edit", "MultiEdit"):
        return len(str(tool_input.get("new_string", "")))
    return 0


def cmd_guard(args: argparse.Namespace) -> int:
    """PreToolUse: a non-blocking note when a tool input is large.

    Large content the orchestrator writes is re-read on every later model call.
    Measured, inline document-writing was the single largest self-inflicted item
    in one program's context. Nothing is blocked -- the model may well be right
    to write it -- but the choice should be made knowing what it costs.
    """
    payload = hook_payload()
    name = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if not isinstance(name, str) or not isinstance(tool_input, dict):
        return 0
    size = _tool_input_size(name, tool_input)
    heredoc = _is_doc_heredoc(name, tool_input)
    if size < (GUARD_HEREDOC_BYTES if heredoc else GUARD_BYTES):
        return 0
    cwd = payload.get("cwd")
    try:
        where = cwd if isinstance(cwd, str) else args.repo
        repo_key, _, _ = repo_identity(where)
        program = resolve_program(repo_key, None, where)
    except OrchError:
        return 0
    if not list_programs(repo_key):
        return 0
    # Cooled down per KIND, so a brief authored by heredoc still speaks when an
    # unrelated large edit has just warned. One shared timer let the rarer and
    # more actionable signal be masked by the commoner one.
    kind = "doc-heredoc" if heredoc else "large-input"
    marker = os.path.join(program_dir(repo_key, program), "guard-warned.json")
    prior = _load_json(marker)
    stamps = prior.get("kinds")
    if not isinstance(stamps, dict):
        stamps = {}
    try:
        last = datetime.fromisoformat(
            stamps.get(kind, "1970-01-01T00:00:00+00:00"))
    except ValueError:
        last = datetime.fromtimestamp(0, timezone.utc)
    if (datetime.now(timezone.utc) - last).total_seconds() < GUARD_COOLDOWN_S:
        return 0
    stamps[kind] = _now()
    try:
        _save_json(marker, {"kinds": stamps, "tool": name, "bytes": size})
    except OSError:
        pass
    if heredoc:
        text = (
            "CONTEXT — you are authoring a document inline (about %dKB of "
            "heredoc), and every byte of it is permanent context for the rest "
            "of this session, re-read on every later model call. Briefs, review "
            "docs, plan patches and reports are exactly the work to delegate: "
            "give a doc-writer worker at economy tier a one-paragraph spec and "
            "hold only the path it returns. Measured in one program: 42 briefs "
            "written this way, 220KB, most of them small enough to look free. "
            "If this one genuinely has to be yours, carry on."
            % (size // 1024 or 1)
        )
    else:
        text = (
            "CONTEXT — this %s input is about %dKB, and it is now permanent "
            "context for the rest of this session, re-read on every later model "
            "call. If it is a document (brief body, review doc, plan patch, "
            "report), a doc-writer worker at economy tier should author it from "
            "a one-paragraph spec, and you should hold only the path. If it "
            "genuinely has to be yours, carry on."
            % (name, size // 1024)
        )
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "additionalContext": text}}))
    return 0


# --------------------------------------------------------------------------- #
# spawn guard: what is spawned must be what was decided
# --------------------------------------------------------------------------- #
#
# `open` decides a lane's rung and resolves it to models; nothing used to check
# the spawn against that decision. One program opened every lane, then spawned
# each on the provider default -- which happened to be the advanced rung, so
# the gap never showed. This PreToolUse hook closes it: a Paseo create_agent
# must carry the entry's label, a model the entry resolved to, and the mode it
# recorded; a RETUNE may not raise the model past what `escalate` recorded, or
# clear it onto the provider default; and follow-up prompts to one lane are
# counted, because each re-reads the lane's whole history.

SPAWN_TOOLS = ("mcp__paseo__create_agent", "mcp__paseo__update_agent",
               "mcp__paseo__send_agent_prompt")
# Claude Code's native subagents. `Task` is the tool's older name.
AGENT_TOOLS = ("Agent", "Task")

# The Agent tool takes no labels, so the entry rides in the prompt as a line of
# its own: `orch_entry: e5`. `open` prints it.
_PROMPT_LABEL_RE = re.compile(
    r"^[ \t]*(%s|%s|%s|%s)[ \t]*:[ \t]*(.+?)[ \t]*$"
    % (LABEL_ENTRY, LABEL_TRACKER, LABEL_PROGRAM, LABEL_OVERRIDE), re.MULTILINE)


def prompt_labels(*texts: Any) -> Dict[str, str]:
    found: Dict[str, str] = {}
    for text in texts:
        for key, value in _PROMPT_LABEL_RE.findall(str(text or "")):
            found.setdefault(key, _scalar(value))
    return found


def agent_tool_model(tool_input: Dict[str, Any]) -> Tuple[Optional[str], bool, str]:
    """(canonical id, long-context?, how it was chosen) for an Agent spawn.

    The `model` parameter wins, and is an alias resolved through the dated
    Claude Code alias table -- so `opus` resolves to whatever that table says
    today, which is how a drifted alias gets caught. Otherwise the agent
    definition `subagent_type` names pins the model. Neither -- or a type that
    pins nothing -- inherits the session's model, which is this harness's
    provider default: whatever the orchestrator happens to run on.
    """
    spend = _spend_module()
    pricing = spend.pricing_module()
    registry = spend.default_rates().registry
    model = tool_input.get("model")
    if model:
        text = str(model).strip()
        long_context = bool(_CONTEXT_SUFFIX.search(text))
        try:
            resolved = registry.resolve_model(_CONTEXT_SUFFIX.sub("", text), "claude-code")
        except pricing.PricingError:
            return None, long_context, "model %r, which no alias table resolves" % text
        return resolved["model"], long_context, "model %r (= %s)" % (text, resolved["model"])
    kind = str(tool_input.get("subagent_type") or "").strip()
    if kind:
        pinned = (pricing.read_agent_definitions().get(kind) or {}).get("model")
        if pinned and pinned != "inherit":
            canonical, long_context = canonical_spawn_model(pinned)
            return canonical, long_context, "agent %s (model %s)" % (kind, pinned)
        return None, False, ("agent type %r, which pins no model and inherits the "
                             "session's" % kind)
    return None, False, "no model and no subagent_type, which inherits the session's model"


def agent_spawn_hints(models: List[str]) -> List[str]:
    """What the Agent tool must be given to spawn each model, per spend."""
    spend = _spend_module()
    pricing = spend.pricing_module()
    registry = spend.default_rates().registry
    index = pricing.index_agents_by_model(pricing.read_agent_definitions(), registry)
    families = {row["id"]: row.get("family") for row in catalogue()["models"]}
    hints = []
    for model in models:
        field = pricing.spawn_field(model, families.get(model), "claude-code", registry, index)
        spawn = field.get("spawn") or {}
        if spawn.get("kind") in ("agent", "routed-agent"):
            hints.append("subagent_type %s" % spawn["value"])
        elif spawn.get("kind") == "alias":
            hints.append("model %s" % spawn["value"])
        for via in field.get("via") or []:
            hints.append("subagent_type %s (%s route)" % (via["value"], via["route"]))
    return hints


def _unspawned(repo_key: str) -> List[str]:
    pending = []
    for prog in [p["program"] for p in list_programs(repo_key)]:
        for _, tdata in _read_all_trackers(repo_key, prog, True, "root"):
            pending += [e["entry"] for e in tdata["entries"]
                        if e["status"] == "pending" and not e.get("agent_id")
                        and not e.get("spawned_model")]
    return pending


def _labelled_entry(repo_key: str, labels: Dict[str, Any]
                    ) -> Tuple[str, Dict[str, Any], Optional[Dict[str, Any]], str]:
    """(tracker path, tracker, entry or None, entry ref) for a spawn's labels."""
    ref = str(labels.get(LABEL_ENTRY) or "").strip()
    program = resolve_program(repo_key, labels.get(LABEL_PROGRAM))
    path = tracker_path(repo_key, program, labels.get(LABEL_TRACKER) or "root")
    data = load_tracker(path)
    try:
        return path, data, find_entry(data, ref), ref
    except OrchError:
        return path, data, None, ref


LANE_LOAD_LINE = "Before anything else, load the working-a-lane skill with the Skill tool."


def lane_load_refusal(repo_key: str, program: str, *texts: Any) -> Tuple[str, str]:
    """(policy level, refusal text or "") for a labelled lane spawn whose prompt
    lacks a line naming both `working-a-lane` and `Skill`. A PreToolUse
    `updatedInput` is not applied to Agent spawns, so the prompt must carry it."""
    level = policy_level(repo_key, program)
    if level not in ("warn", "strict"):
        return level, ""
    for text in texts:
        for line in str(text or "").lower().splitlines():
            if LANE_SKILL in line and "skill" in line:
                return level, ""
    return level, ("a lane prompt must tell its worker to load the %s skill -- the "
                   "Skill tool is the only way a subagent loads it. Add this line: "
                   "%s" % (LANE_SKILL, LANE_LOAD_LINE))


def _deny(reason: str) -> int:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": reason}}))
    return 0


def _advise(text: str) -> int:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "additionalContext": text}}))
    return 0


def _entry_by_agent(repo_key: str, agent_id: str
                    ) -> Optional[Tuple[str, Dict[str, Any], Dict[str, Any]]]:
    for prog in [p["program"] for p in list_programs(repo_key)]:
        pdir = program_dir(repo_key, prog)
        for name in tracker_names(pdir):
            path = os.path.join(pdir, name + ".json")
            data = load_tracker(path)
            for entry in data["entries"]:
                if entry.get("agent_id") == agent_id:
                    return path, data, entry
    return None


def _check_spawn_model(entry: Dict[str, Any], value: Any, verb: str) -> Optional[str]:
    """A refusal reason, or None when the model honours the entry's decision."""
    canonical, long_context = canonical_spawn_model(value)
    return _check_resolved(entry, canonical, long_context, value, verb)


def _check_spawn_thinking(entry: Dict[str, Any], canonical: Optional[str],
                          supplied: Any, verb: str) -> Optional[str]:
    """Refuse an omitted or mismatched concrete option the catalogue declared."""
    expected = expected_thinking_option(entry, canonical)
    if expected is None:
        return None
    if supplied != expected:
        return ("%s %s on %s requires settings.thinkingOptionId=%r for its %s "
                "policy effort; got %r. Omitting it selects the provider default."
                % (verb, entry["entry"], canonical, expected,
                   entry.get("effort") or "default", supplied))
    return None


def _check_resolved(entry: Dict[str, Any], canonical: Optional[str],
                    long_context: bool, value: Any, verb: str) -> Optional[str]:
    allowed = entry.get("resolved_models")
    if long_context and not entry.get("long_context"):
        return ("%s %s asks for a long-context variant (%s), which is its own "
                "dial and escalation-only: `orch escalate %s --long-context "
                "--scope task|attempt --reason ... --evidence ...` if the working "
                "set genuinely does not fit." % (verb, entry["entry"], value, entry["entry"]))
    if allowed is None or (not allowed and not entry.get("exclude_lineages")):
        return None
    if not allowed:
        # Written before an empty resolution was refused. Nothing independent is
        # recorded, which is not the same as nothing to enforce.
        return ("%s %s, which excludes lineage %s and resolved to no model. Move it "
                "to a rung that has one: `orch update %s --model <rung>`."
                % (verb, entry["entry"], ", ".join(entry["exclude_lineages"]),
                   entry["entry"]))
    if canonical is None:
        return ("%s %s names model %s, which does not resolve to a canonical id. "
                "An alias is refused because what it names drifts, and an "
                "inherited model is whatever the session runs on. Use one of: %s."
                % (verb, entry["entry"], value if isinstance(value, str) and
                   " " in value else repr(value), ", ".join(allowed)))
    if canonical not in allowed:
        return ("%s %s with %s, but the entry is on the %s rung%s, which resolves "
                "to: %s. To go higher, `orch escalate %s` on a recorded signal "
                "first; to spawn it anyway, label %s: \"<why>\" and it is flagged "
                "on the roster." % (
                    verb, entry["entry"], canonical, entry.get("model"),
                    (" excluding lineage %s" % ", ".join(entry["exclude_lineages"]))
                    if entry.get("exclude_lineages") else "",
                    ", ".join(allowed), entry["entry"], LABEL_OVERRIDE))
    return None


def cmd_spawn_guard(args: argparse.Namespace) -> int:
    """Fail open on anything unexpected, and never exit 2.

    Claude Code reads a PreToolUse exit 2 as a blocking refusal, and `main`
    maps OrchError to 2 -- so an unreadable tracker would otherwise refuse
    every spawn. Refusal is only ever the explicit `deny` below.
    """
    try:
        return _spawn_guard(args)
    except Exception as exc:  # the guard's own failure is not the lane's
        print("orch spawn-guard: skipped (%s)" % exc, file=sys.stderr)
        return 0


def _spawn_guard(args: argparse.Namespace) -> int:
    payload = hook_payload()
    name = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if name not in SPAWN_TOOLS + AGENT_TOOLS or not isinstance(tool_input, dict):
        return 0
    cwd = payload.get("cwd")
    try:
        repo_key, _, _ = repo_identity(cwd if isinstance(cwd, str) else args.repo)
    except OrchError:
        return 0
    if not list_programs(repo_key):
        return 0

    if name in AGENT_TOOLS:
        labels = prompt_labels(tool_input.get("prompt"), tool_input.get("description"))
        ref = str(labels.get(LABEL_ENTRY) or "").strip()
        if ref.lower() == "none":
            return 0
        if not ref:
            pending = _unspawned(repo_key)
            if not pending:
                return 0
            return _deny(
                "entries %s are recorded and not yet spawned, and this subagent "
                "names none of them. Put the line `%s: eN` that `orch open` "
                "printed in its prompt, or `%s: none` for a subagent that is not "
                "a lane." % (", ".join(pending), LABEL_ENTRY, LABEL_ENTRY))
        path, data, entry, ref = _labelled_entry(repo_key, labels)
        if entry is None:
            return _deny("subagent prompt names %s: %s, which is not an open entry."
                         % (LABEL_ENTRY, ref))
        level, load_refusal = lane_load_refusal(
            repo_key, resolve_program(repo_key, labels.get(LABEL_PROGRAM)),
            tool_input.get("prompt"))
        if load_refusal and level == "strict":
            return _deny(load_refusal)
        canonical, long_context, how = agent_tool_model(tool_input)
        refusal = _check_resolved(entry, canonical, long_context, how, "spawning")
        override = str(labels.get(LABEL_OVERRIDE) or "").strip()
        if refusal and not (override and not is_placeholder(override)):
            hints = agent_spawn_hints(entry.get("resolved_models") or [])
            return _deny(refusal + (" Spawn with: %s." % "; ".join(hints) if hints else
                                    " No current alias or agent definition spawns those "
                                    "models: `spend agents --write` pins one."))
        entry["spawned_model"] = canonical or how
        entry["spawned_via"] = "agent-tool"
        if refusal:
            entry["spawn_override"] = override
            entry["notes"].append({"at": _now(), "note": "spawn override: %s" % override})
        entry["updated_at"] = _now()
        save_tracker(path, data)
        return _advise(load_refusal) if load_refusal else 0

    if name == "mcp__paseo__create_agent":
        labels = tool_input.get("labels") or {}
        ref = str(labels.get(LABEL_ENTRY) or "").strip()
        if ref.lower() == "none":
            return 0
        if not ref:
            pending = _unspawned(repo_key)
            if not pending:
                return 0
            return _deny(
                "entries %s are recorded and not yet spawned, and this spawn "
                "names none of them. Label it with the entry `orch open` printed "
                "(labels {\"%s\": \"eN\"}), or %s: \"none\" for an agent "
                "that is not a lane." % (", ".join(pending), LABEL_ENTRY, LABEL_ENTRY))
        # A label naming no entry is the orchestrator's mistake and is refused;
        # a tracker that cannot be read is the guard's, and fails open above.
        program = resolve_program(repo_key, labels.get(LABEL_PROGRAM))
        path = tracker_path(repo_key, program, labels.get(LABEL_TRACKER) or "root")
        data = load_tracker(path)
        try:
            entry = find_entry(data, ref)
        except OrchError as exc:
            return _deny("spawn labelled %s=%s, but %s" % (LABEL_ENTRY, ref, exc))
        level, load_refusal = lane_load_refusal(
            repo_key, program, tool_input.get("initialPrompt"), tool_input.get("prompt"))
        if load_refusal and level == "strict":
            return _deny(load_refusal)
        settings = tool_input.get("settings") or {}
        mode = settings.get("modeId")
        if not mode or mode != entry.get("mode"):
            return _deny(
                "%s was recorded with mode %r and this spawn sets %r. An omitted "
                "mode comes up as Always Ask and halts the worker on its first "
                "tool call; pass settings {\"modeId\": %s}."
                % (entry["entry"], entry.get("mode"), mode, json.dumps(entry.get("mode"))))
        override = str(labels.get(LABEL_OVERRIDE) or "").strip()
        refusal = _check_spawn_model(entry, tool_input.get("provider"), "spawning")
        canonical, _ = canonical_spawn_model(tool_input.get("provider"))
        if not refusal:
            refusal = _check_spawn_thinking(
                entry, canonical, settings.get("thinkingOptionId"), "spawning")
        if refusal and not (override and not is_placeholder(override)):
            return _deny(refusal)
        entry["spawned_model"] = canonical or str(tool_input.get("provider"))
        entry["spawned_thinking"] = settings.get("thinkingOptionId")
        if refusal:
            entry["spawn_override"] = override
            entry["notes"].append({"at": _now(), "note": "spawn override: %s" % override})
        entry["updated_at"] = _now()
        save_tracker(path, data)
        return _advise(load_refusal) if load_refusal else 0

    agent_id = str(tool_input.get("agentId") or "")
    found = _entry_by_agent(repo_key, agent_id) if agent_id else None
    if not found:
        return 0
    path, data, entry = found

    if name == "mcp__paseo__update_agent":
        settings = tool_input.get("settings") or {}
        if "model" not in settings:
            canonical, _ = canonical_spawn_model(entry.get("spawned_model"))
            refusal = _check_spawn_thinking(
                entry, canonical, settings.get("thinkingOptionId"), "retuning")
            if refusal:
                return _deny(refusal)
            if "thinkingOptionId" in settings:
                entry["spawned_thinking"] = settings["thinkingOptionId"]
                entry["updated_at"] = _now()
                save_tracker(path, data)
            return 0
        if settings["model"] is None:
            return _deny(
                "clearing %s's model puts the lane on the provider default, which "
                "is whatever the provider currently selects -- the most expensive "
                "rung anyone reaches by accident. Set one of: %s."
                % (entry["entry"], ", ".join(entry.get("resolved_models") or [])))
        refusal = _check_spawn_model(entry, settings["model"], "retuning")
        canonical, _ = canonical_spawn_model(settings["model"])
        if not refusal:
            refusal = _check_spawn_thinking(
                entry, canonical, settings.get("thinkingOptionId"), "retuning")
        if refusal:
            return _deny(refusal)
        entry["spawned_model"] = canonical or str(settings["model"])
        if "thinkingOptionId" in settings:
            entry["spawned_thinking"] = settings["thinkingOptionId"]
        entry["updated_at"] = _now()
        save_tracker(path, data)
        return 0

    # send_agent_prompt: a follow-up round to a running lane.
    entry["prompts_sent"] = int(entry.get("prompts_sent") or 0) + 1
    save_tracker(path, data)
    if entry["prompts_sent"] <= LANE_ROUNDS_MAX:
        return 0
    return _advise(
        "LANE ROUNDS -- this is follow-up %d to %s, and every follow-up re-reads "
        "the lane's whole history, so each round costs more than the last. A "
        "fresh agent from the brief plus its progress artifact pays one ramp-up "
        "and then runs cheap: `orch open` the same brief again, spawn from it, "
        "and `orch close` this entry. A task-scope escalation carries to the "
        "fresh lane; an attempt-scope one does not. "
        "If this round is genuinely small, carry on."
        % (entry["prompts_sent"], entry["entry"]))


# --------------------------------------------------------------------------- #
# cli
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
# statusline: the one status surface the model never pays for
# --------------------------------------------------------------------------- #
#
# An orchestrator that narrates -- "three lanes running, two intakes pending" --
# pays for that sentence on every later model call, because its own output is
# re-read as input for the rest of the session. A status line is the opposite
# trade: the harness draws it as chrome, the human reads it, and not one token
# of it reaches a model. Two rules follow, and they are the whole design:
#
#   1. Read only what is already on disk. Anything needing a transcript, a
#      substrate query, or another process is cached or left out. This runs on
#      every assistant message; it must not become the turn's biggest cost.
#   2. Never fail, and never speak when there is nothing to say. A renderer that
#      throws, or that shows noise in a repo with no program, is a renderer the
#      human switches off -- and it is then worth nothing at the moment it
#      would have mattered.
#
# The same JSON feeds a GUI surface (see references/statusline.md), so the
# rendering rules live here rather than in each adapter.

# Seconds to wait for a harness to write its payload. Only spent when a caller
# leaves stdin open without writing; pass `--stdin never` to skip it entirely.
STDIN_WAIT_S = float(os.environ.get("ORCH_STATUSLINE_STDIN_WAIT", 2.0))
# Seconds a borrowed `track` count may be reused. That segment is the only one
# that spawns a process, so it is the only one that needs a cache.
TRACK_TTL_S = int(os.environ.get("ORCH_STATUSLINE_TRACK_TTL", 15))
# Age past which a spend figure renders as approximate. The turn-end cost hook
# refreshes it; a stale number means that hook stopped running, not that the
# spending stopped.
COST_STALE_S = int(os.environ.get("ORCH_STATUSLINE_COST_STALE", 900))
# Percent of the compaction window. Low on purpose: rotating early is the
# cheapest saving available, so the warning has to arrive while it is still a
# choice (references/cost.md).
CTX_WARN_PCT = int(os.environ.get("ORCH_STATUSLINE_CTX_WARN", 60))
CTX_URGENT_PCT = int(os.environ.get("ORCH_STATUSLINE_CTX_URGENT", 80))
DEFAULT_WINDOW = 200_000

STATUS_SEGMENTS = ("prog", "lanes", "inbox", "cost", "ctx", "alerts", "track")

_ANSI = {"bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33",
         "blue": "34", "magenta": "35", "cyan": "36"}


def _paint(text: str, style: str, color: bool) -> str:
    if not color or not style:
        return text
    codes = ";".join(_ANSI[s] for s in style.split() if s in _ANSI)
    return "\033[%sm%s\033[0m" % (codes, text) if codes else text


def _payload_from_stdin(mode: str) -> Dict[str, Any]:
    """The harness payload, or an empty dict -- never a block and never a raise.

    Claude Code pipes one JSON document and waits for stdout. Other callers pipe
    nothing and may hold the pipe open forever, which is why this waits for
    readability first instead of reading unconditionally.
    """
    if mode == "never":
        return {}
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
    except (AttributeError, ValueError):
        return {}
    try:
        import select
        if not select.select([sys.stdin], [], [], STDIN_WAIT_S)[0]:
            return {}
    except Exception:  # no select for this handle: fall through and read
        pass
    try:
        raw = sys.stdin.read()
    except (OSError, ValueError):
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _payload_cwd(payload: Dict[str, Any]) -> Optional[str]:
    workspace = payload.get("workspace") or {}
    for value in (workspace.get("current_dir"), payload.get("cwd"),
                  workspace.get("project_dir")):
        if isinstance(value, str) and value:
            return value
    return None


# --------------------------------------------------------------------------- #
# cost snapshots: measured once by the turn-end hook, read cheaply here

def cost_snapshot_dir(repo_key: str, program: str) -> str:
    return os.path.join(program_dir(repo_key, program), "cost")


def record_cost_usage(repo_key: str, program: str, target: str,
                      usage: Dict[str, Any]) -> None:
    """Write down what a transcript read already measured.

    A transcript is megabytes and the status line runs on every assistant
    message, so the renderer must never read one. The turn-end cost hook has
    already paid for that read; this makes the result readable in a few
    microseconds. One file per target, because every lane's hook writes its own
    and a shared file would make them lose each other's numbers.
    """
    _save_json(
        os.path.join(cost_snapshot_dir(repo_key, program),
                     inbox_slug(target) + ".json"),
        {"target": target,
         "cost": round(float(usage.get("cost", 0.0)), 4),
         "cost_per_step": round(float(usage.get("cost_per_step", 0.0)), 4),
         "context": int(usage.get("context", 0)),
         "steps": int(usage.get("steps", 0)),
         "at": _now()},
    )


def load_cost_snapshots(repo_key: str, program: str) -> Dict[str, Dict[str, Any]]:
    root = cost_snapshot_dir(repo_key, program)
    out: Dict[str, Dict[str, Any]] = {}
    if not os.path.isdir(root):
        return out
    for fname in sorted(os.listdir(root)):
        if not fname.endswith(".json"):
            continue
        data = _load_json(os.path.join(root, fname))
        if data:
            out[fname[:-5]] = data
    return out


def _age_seconds(stamp: Optional[str]) -> Optional[float]:
    if not stamp:
        return None
    try:
        # 3.9's fromisoformat rejects a trailing `Z`; a hand-set stamp has one.
        when = datetime.fromisoformat(stamp[:-1] + "+00:00" if stamp.endswith("Z") else stamp)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - when).total_seconds())


# --------------------------------------------------------------------------- #
# the one borrowed number

def _track_counts(repo_root: str, cache_path: str,
                  mode: str) -> Optional[Dict[str, Any]]:
    """How many `track` items await a human, when this repo happens to use track.

    One number, obtained by asking the `track` CLI rather than by reading its
    files: agent-track owns that model, and a second parser of its markdown
    would go stale exactly when it disagreed. Everything else it computes --
    critical path, blockers, per-item detail -- stays its job, and this segment
    disappears entirely in a repo without it.
    """
    if mode == "off" or not os.path.isdir(os.path.join(repo_root, ".track")):
        return None
    cached = _load_json(cache_path)
    fresh = cached.get("at_ts")
    if isinstance(fresh, (int, float)) and (time.time() - fresh) < TRACK_TTL_S:
        return cached.get("counts")
    exe = shutil.which("track")
    if not exe:
        return None
    try:
        done = subprocess.run(
            [exe, "inbox", "--json", "--cwd", repo_root],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5,
        )
        items = json.loads(done.stdout.decode("utf-8", "replace") or "[]")
    except Exception:
        # Last good value beats a blank: a slow CLI is not news.
        return cached.get("counts")
    counts = {"awaiting": len(items) if isinstance(items, list) else 0}
    try:
        _save_json(cache_path, {"at_ts": time.time(), "counts": counts})
    except OSError:
        pass
    return counts


# --------------------------------------------------------------------------- #
# collection

def collect_status(args: argparse.Namespace,
                   payload: Dict[str, Any]) -> Dict[str, Any]:
    """Everything both surfaces render, from disk only. {} means say nothing."""
    repo_key, root, _ = repo_identity(args.repo)
    programs = [p["program"] for p in list_programs(repo_key)]
    if not programs:
        # Nothing was ever orchestrated in this repo. Silence is the answer.
        return {}
    program = args.program or (programs[0] if len(programs) == 1 else None)
    status: Dict[str, Any] = {
        "repo": os.path.basename(root), "repo_path": root,
        "program": program, "programs": programs, "at": _now(),
    }
    if program is None:
        # Same refusal as everywhere else: naming the choice beats guessing it.
        status["ambiguous"] = True
        return status

    counts = {"running": 0, "pending": 0, "harvested": 0}
    flags = {"no_agent_id": 0, "queued_message": 0, "brief_missing": 0}
    entries: List[Dict[str, Any]] = []
    try:
        trackers = _read_all_trackers(repo_key, program, True, "root")
    except OrchError:
        trackers = []
    for name, data in trackers:
        for entry in data.get("entries", []):
            state = entry.get("status") or "pending"
            counts[state] = counts.get(state, 0) + 1
            row_flags = []
            if state == "pending" and not entry.get("agent_id"):
                flags["no_agent_id"] += 1
                row_flags.append("no-agent-id")
            if entry.get("pending_message"):
                flags["queued_message"] += 1
                row_flags.append("msg-queued")
            brief = entry.get("brief_path")
            if brief and not os.path.exists(brief):
                flags["brief_missing"] += 1
                row_flags.append("brief-missing")
            entries.append({
                "tracker": name,
                "entry": entry.get("entry"),
                "status": state,
                "title": entry.get("title"),
                "agent_id": entry.get("agent_id"),
                "session_name": entry.get("session_name"),
                "worktree": entry.get("worktree"),
                "archetype": entry.get("archetype"),
                "model": entry.get("model"),
                "child_tracker": entry.get("child_tracker"),
                "flags": row_flags,
            })
    status["lanes"] = {"counts": counts, "flags": flags,
                       "total": sum(counts.values()), "entries": entries,
                       "plan_doc": trackers[0][1].get("plan_doc")
                       if trackers else None}

    try:
        _, target = resolve_target(args, repo_key)
    except OrchError:
        target = None
    mine_slug = None
    if target:
        try:
            mine_slug = inbox_slug(target)
        except OrchError:
            mine_slug = None
    mine: Optional[int] = 0 if target else None
    others: List[Dict[str, Any]] = []
    idir = inbox_dir(repo_key, program)
    for fname in sorted(os.listdir(idir)) if os.path.isdir(idir) else []:
        if not fname.endswith(".jsonl"):
            continue
        slug = fname[: -len(".jsonl")]
        items, _total = _read_pending(os.path.join(idir, fname),
                                      os.path.join(idir, slug + ".cursor"))
        if slug == mine_slug:
            mine = len(items)
        elif items:
            others.append({"name": slug, "pending": len(items)})
    status["inbox"] = {
        "target": target, "pending": mine, "others": others,
        "others_pending": sum(o["pending"] for o in others),
    }
    status["frontdesk"] = _load_json(frontdesk_path(repo_key, program)).get("target")

    snapshots = load_cost_snapshots(repo_key, program)
    mine_snap = snapshots.get(mine_slug or "", {})
    program_cost = sum(float(s.get("cost", 0.0) or 0.0)
                       for s in snapshots.values())
    ages = [a for a in (_age_seconds(s.get("at")) for s in snapshots.values())
            if a is not None]
    session_cost = (payload.get("cost") or {}).get("total_cost_usd")
    if session_cost is None and mine_snap:
        session_cost = mine_snap.get("cost")
    budget = load_budget(repo_key, program)
    status["cost"] = {
        "program": round(program_cost, 2) if snapshots else None,
        "session": round(float(session_cost), 2) if session_cost is not None else None,
        "per_step": mine_snap.get("cost_per_step"),
        "limit": budget.get("limit"),
        "measured_targets": len(snapshots),
        "stale": bool(ages) and min(ages) > COST_STALE_S,
        "age_s": round(min(ages)) if ages else None,
    }

    window = payload.get("context_window") or {}
    tokens = window.get("used_tokens") or mine_snap.get("context") or 0
    total = int(window.get("total_tokens") or 0) or int(
        os.environ.get("ORCH_AUTOCOMPACT_WINDOW") or 0) or DEFAULT_WINDOW
    percent = window.get("used_percentage")
    if percent is None and tokens:
        percent = 100.0 * tokens / total
    status["context"] = {
        "percent": round(float(percent), 1) if percent is not None else None,
        "tokens": int(tokens) or None, "window": total,
    }

    # Same thresholds the turn-end cost hook advises on, so the two surfaces
    # cannot disagree about whether something is wrong.
    alerts = []
    if tokens and tokens >= CONTEXT_URGENT:
        alerts.append("rotate")
    elif percent is not None and percent >= CTX_URGENT_PCT:
        alerts.append("rotate")
    elif (tokens and tokens >= CONTEXT_WARN) or (
            percent is not None and percent >= CTX_WARN_PCT):
        alerts.append("ctx")
    if budget.get("limit") and program_cost >= float(budget["limit"]):
        alerts.append("budget")
    if counts.get("running", 0) >= FANOUT_WARN:
        alerts.append("fanout")
    if flags["no_agent_id"]:
        alerts.append("unrecorded")
    if flags["brief_missing"]:
        alerts.append("brief")
    status["alerts"] = alerts

    status["track"] = _track_counts(
        root, os.path.join(program_dir(repo_key, program), "track-cache.json"),
        getattr(args, "track", "auto"))
    return status


# --------------------------------------------------------------------------- #
# rendering

def _glyphs(ascii_only: bool) -> Dict[str, str]:
    if ascii_only:
        return {"inbox": "in ", "sep": " | ", "alert": "!"}
    return {"inbox": "✉", "sep": " · ", "alert": "!"}


def render_status_line(status: Dict[str, Any], color: bool = True,
                       ascii_only: bool = False,
                       segments: Optional[Any] = None) -> str:
    """The compact line. Empty string when there is nothing worth a pixel."""
    if not status:
        return ""
    want = set(segments or STATUS_SEGMENTS)
    g = _glyphs(ascii_only)
    parts: List[str] = []

    if "prog" in want:
        label = "orch"
        if status.get("program") and status["program"] != "default":
            label = "orch:%s" % status["program"]
        parts.append(_paint(label, "dim", color))
    if status.get("ambiguous"):
        parts.append(_paint("pick --program (%s)"
                            % ", ".join(status.get("programs", [])),
                            "yellow", color))
        return g["sep"].join(parts)

    lanes = status.get("lanes") or {}
    counts = lanes.get("counts") or {}
    flags = lanes.get("flags") or {}
    if "lanes" in want:
        if not lanes.get("total"):
            parts.append(_paint("idle", "dim", color))
        else:
            if counts.get("running"):
                parts.append(_paint("%d run" % counts["running"], "green", color))
            if counts.get("pending"):
                parts.append(_paint(
                    "%d pend" % counts["pending"],
                    "yellow" if flags.get("no_agent_id") else "dim", color))
            if counts.get("harvested"):
                parts.append(_paint("%d harv" % counts["harvested"], "dim", color))

    inbox = status.get("inbox") or {}
    if "inbox" in want and (inbox.get("pending") or inbox.get("others_pending")):
        text = g["inbox"] + (str(inbox["pending"]) if inbox.get("pending") else "")
        if inbox.get("others_pending"):
            text += "+%d" % inbox["others_pending"]
        parts.append(_paint(text, "cyan bold" if inbox.get("pending")
                            else "dim", color))

    cost = status.get("cost") or {}
    if "cost" in want and cost.get("program") is not None:
        text = "$%s" % _money(cost["program"])
        limit = cost.get("limit")
        if limit:
            text += "/%s" % _money(limit)
        if cost.get("stale"):
            text += "~"
        style = "dim"
        if limit and cost["program"] >= float(limit):
            style = "red bold"
        elif limit and cost["program"] >= 0.8 * float(limit):
            style = "yellow"
        parts.append(_paint(text, style, color))

    ctx = status.get("context") or {}
    if "ctx" in want and ctx.get("percent") is not None:
        percent = ctx["percent"]
        style = ("red bold" if percent >= CTX_URGENT_PCT
                 else "yellow" if percent >= CTX_WARN_PCT else "dim")
        parts.append(_paint("ctx %d%%" % round(percent), style, color))

    if "alerts" in want and status.get("alerts"):
        parts.append(_paint(g["alert"] + " ".join(status["alerts"]),
                            "red bold", color))

    track = status.get("track") or {}
    if "track" in want and track.get("awaiting"):
        parts.append(_paint("trk %d" % track["awaiting"], "magenta", color))

    return g["sep"].join(p for p in parts if p)


def _money(value: Any) -> str:
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return "?"
    return "%.0f" % amount if amount >= 10 else "%.2f" % amount


def render_status_lines(status: Dict[str, Any], color: bool = True,
                        ascii_only: bool = False, max_lanes: int = 5,
                        width: int = 0,
                        segments: Optional[Any] = None) -> List[str]:
    """The compact line, then one row per lane. For a taller status bar."""
    first = render_status_line(status, color, ascii_only, segments)
    if not first:
        return []
    lines = [first]
    entries = ((status.get("lanes") or {}).get("entries") or [])[:max_lanes]
    limit = width or int(os.environ.get("COLUMNS") or 0) or 100
    for entry in entries:
        who = entry.get("session_name") or (entry.get("agent_id") or "-")[:8]
        # Flags before the title: the title is what gets truncated, and a
        # dispatch with no recorded agent id is the thing worth reading first.
        row = "  %s %s %s %s%s" % (
            entry.get("entry"), entry.get("status"), who,
            ("[%s] " % " ".join(entry["flags"])) if entry.get("flags") else "",
            entry.get("title") or "")
        if len(row) > limit:
            row = row[: max(0, limit - 1)] + "…"
        lines.append(_paint(row, "dim", color))
    remaining = (status.get("lanes") or {}).get("total", 0) - len(entries)
    if remaining > 0:
        lines.append(_paint("  +%d more" % remaining, "dim", color))
    return lines


def cmd_statusline(args: argparse.Namespace) -> int:
    payload = _payload_from_stdin(args.stdin)
    if args.repo == ".":
        args.repo = _payload_cwd(payload) or args.repo
    color = args.color == "always" or (
        args.color == "auto" and not os.environ.get("NO_COLOR"))
    segments = [s.strip() for s in args.segments.split(",")
                if s.strip()] if args.segments else None
    try:
        # JSON is what a GUI adapter consumes, so its strings carry no escapes.
        paint = color and args.format != "json"
        status = collect_status(args, payload)
        line = render_status_line(status, paint, args.ascii, segments)
        lines = render_status_lines(status, paint, args.ascii, args.max_lanes,
                                    args.width, segments)
    except Exception:
        # The module note applies: a renderer that reports its own failure into
        # the harness's chrome is a renderer that gets removed. --debug when
        # something is wrong; silence otherwise.
        if args.debug:
            raise
        return 0
    if args.format == "json":
        print(json.dumps({**status, "line": line, "lines": lines}, indent=2))
        return 0
    if args.format == "multiline":
        for row in lines:
            print(row)
        return 0
    if line:
        print(line)
    return 0


# --------------------------------------------------------------------------- #
# compaction: measure the floor, and catch a window set too low
# --------------------------------------------------------------------------- #
#
# Compaction is the rotation mechanism, so its threshold is a safety-critical
# setting rather than a tuning knob. The failure it can cause is specific: a
# session has an irreducible FLOOR -- system prompt, tool schemas, skill and
# project instructions, plus the compaction summary and whatever the
# session-start hooks print -- and a window set near that floor leaves almost no
# working room. The session then compacts, lands back at or above the trigger,
# and compacts again. Measured across this machine's transcripts, session-open
# floors ran 7K to 97K (p90 50K) and post-compaction floors in coding worktrees
# ran 39K to 63K, so "200K" is safe in one repo and a loop in another.
#
# Everything here therefore works from a MEASURED floor rather than a constant,
# and expresses the safeguard as a ratio. No model tokens are spent: the
# transcript is read on disk, exactly as `orch cost` does.

# Working room as a multiple of the floor. At 3, two thirds of the window is
# usable, which is the smallest margin under which none of the observed floors
# produces a loop.
FLOOR_SAFETY_RATIO = float(os.environ.get("ORCH_FLOOR_RATIO", 3.0))

# What to set when nothing has been measured yet. A blind default has to survive
# the worst floor seen on this machine (97K at session open), not the median --
# hence 300K rather than the 200K a measured floor of 50K would justify.
WINDOW_BLIND_DEFAULT = int(os.environ.get("ORCH_AUTOCOMPACT_WINDOW", 300_000) or 0)

# The smallest window this tool will ever recommend, whatever the floor says.
# Everything here is a SAFETY device, and a safety device that recommends
# lowering a setting has misunderstood its job: `cost.md` shows a lower window
# is genuinely cheaper per unit of work, so choosing to go below this is a
# deliberate cost decision, never something a floor measurement should trigger.
# 200K is also where the harness was observed to fire by default in these repos.
WINDOW_SAFE_MIN = int(os.environ.get("ORCH_WINDOW_MIN", 200_000))

# The harness clamps the window into this range; a recommendation outside it
# would silently become something else.
WINDOW_FLOOR = 100_000
WINDOW_CEILING = 1_000_000

# What the compaction summary and the session-start hooks add on top of a
# session-open floor. A floor measured before this session's first compaction
# has not paid for the summary yet, so it understates the figure that actually
# matters -- where the NEXT cycle starts. Measured, post-compaction floors ran
# 5-15K above session-open floors in the same repos; this errs to the top of
# that range because the consequence of erring low is a loop.
SUMMARY_ALLOWANCE = int(os.environ.get("ORCH_SUMMARY_ALLOWANCE", 15_000))

# Two compactions closer together than this are not a cycle, they are a loop.
# Healthy cycles in the measured transcripts ran 76-140 model calls apart.
LOOP_CALL_GAP = int(os.environ.get("ORCH_LOOP_CALL_GAP", 15))

# The roles whose context ACCUMULATES, and therefore the only ones an early
# compaction window helps. An orchestrator or a front desk lives for the whole
# program; a worker's context dies with its task -- a long lane grows past 300K
# before that, but the growth is not carried into the next lane -- so it has
# nothing to gain from an early window and a half-finished task to lose to one.
# Membership is read from the worktree's inbox claim rather than from
# anything passed at spawn: `agent.session_open` exposes no labels, and the
# claim is a role name the skill already maintains (`root`, `frontdesk`).
LONG_LIVED_ROLES = tuple(
    r.strip() for r in os.environ.get(
        "ORCH_AUTOCOMPACT_ROLES", "root,frontdesk,integrator").split(",")
    if r.strip())

# A call carrying less than this is a title generation or a similar side call,
# not a step of the conversation, and would drag the floor estimate down.
MIN_REAL_CONTEXT = 1_000


def compaction_path(repo_key: str, program: str) -> str:
    return os.path.join(program_dir(repo_key, program), "compaction.json")


# Where a long-lived role is compacted on purpose, at the end of a turn, rather
# than left for the harness window. Measured, one orchestrator ran to 642K with
# no automatic compaction at all, and its two compactions were the human typing
# `/compact`. A turn end is a seam by construction -- lanes keep running, and
# whatever the orchestrator meant to come back to rides in the prompt's
# "Do first" list. Never below the loop-safe window for the measured floor.
COMPACT_AT = int(os.environ.get("ORCH_COMPACT_AT", 300_000) or 0)

# One request per session per this many seconds. A `/compact` that was sent but
# did not land (a human typed first, the provider refused) must not be re-sent
# on every turn end.
COMPACT_RETRY_S = int(os.environ.get("ORCH_COMPACT_RETRY_S", 600))

# A `/compact` interrupted by an incoming notification (a lane finishing) is
# recorded in the transcript as a `local_command` row, and the compaction never
# happens. That is not "possibly in flight", so it is retried on a short
# exponential backoff -- BACKOFF * 2^(n-1) seconds after attempt n was cancelled
# -- instead of waiting out COMPACT_RETRY_S. At most MAX_ATTEMPTS per WINDOW from
# the first, so a notification storm cannot turn this into a retry loop.
COMPACT_CANCELED = "Compaction canceled."
COMPACT_BACKOFF_S = int(os.environ.get("ORCH_COMPACT_BACKOFF_S", 60))
COMPACT_MAX_ATTEMPTS = int(os.environ.get("ORCH_COMPACT_MAX_ATTEMPTS", 4))
COMPACT_ATTEMPT_WINDOW_S = int(os.environ.get("ORCH_COMPACT_ATTEMPT_WINDOW_S", 1800))

# A compaction leaves the agent idle: unlike a rotation, nothing starts the next
# turn, so the "Do first" list would wait for the human. The follow-up prompt is
# that missing first turn. It is sent once, only after a compaction this tool
# asked for has actually landed, and not at all past this age -- by then a human
# has plainly been driving.
COMPACT_FOLLOWUP_S = int(os.environ.get("ORCH_COMPACT_FOLLOWUP_S", 1800))


# The harness window is the BACKSTOP to turn-end compaction, not a competitor:
# it catches the turn that never ends, which the plugin cannot reach. Set at or
# under ORCH_COMPACT_AT it would fire first, mid-turn, with the repo's generic
# summary instead of the orchestrator prompt -- so while turn-end compaction is
# on, the window sits this far above its threshold.
COMPACT_WINDOW_MARGIN = int(os.environ.get("ORCH_COMPACT_WINDOW_MARGIN", 150_000))


def backstop_window(window: int) -> int:
    """`window`, raised clear of ORCH_COMPACT_AT when that is enabled. Pure."""
    if not COMPACT_AT:
        return window
    return min(max(window, COMPACT_AT + COMPACT_WINDOW_MARGIN), WINDOW_CEILING)


def compact_prompt_path() -> str:
    here = os.path.dirname(os.path.realpath(__file__))
    return os.path.join(os.path.dirname(here), "assets", "compact-prompt.md")


def compact_prompt() -> str:
    with open(compact_prompt_path(), "r", encoding="utf-8") as fh:
        return fh.read().strip()


def compact_followup_prompt() -> str:
    path = os.path.join(os.path.dirname(compact_prompt_path()), "compact-followup.md")
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read().strip()


def followup_due(scan: Dict[str, Any], requested: Dict[str, Any],
                 session: str, now: float) -> Tuple[bool, str]:
    """Whether the compaction this tool requested has landed and needs its
    first turn. Pure."""
    if requested.get("session") != session:
        return False, "no compaction was requested for this session"
    if requested.get("followup") != "pending":
        return False, "follow-up already %s" % (requested.get("followup") or "not owed")
    if now - float(requested.get("at_epoch") or 0) > COMPACT_FOLLOWUP_S:
        return False, "requested over %ds ago" % COMPACT_FOLLOWUP_S
    if int(scan.get("compactions") or 0) <= int(requested.get("compactions") or 0):
        return False, "the requested compaction has not landed yet"
    return True, "compaction landed"


def transcript_for_session(session_id: str, cwd: str) -> Optional[str]:
    """A Claude Code transcript by session id: the cwd's project dir first."""
    if not re.fullmatch(r"[A-Za-z0-9-]+", session_id or ""):
        return None
    name = session_id + ".jsonl"
    pdir = project_dir_for(cwd) if os.path.isdir(cwd) else None
    if pdir and os.path.isfile(os.path.join(pdir, name)):
        return os.path.join(pdir, name)
    base = os.path.join(os.path.expanduser("~"), ".claude", "projects")
    try:
        for entry in os.listdir(base):
            candidate = os.path.join(base, entry, name)
            if os.path.isfile(candidate):
                return candidate
    except OSError:
        pass
    return None


def _iso_epoch(stamp: Any) -> float:
    """Epoch seconds of a transcript's ISO UTC timestamp, 0.0 if unreadable."""
    try:
        text = str(stamp)
        when = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return when.timestamp()
    except ValueError:
        return 0.0


def compaction_cancelled_at(scan: Dict[str, Any], requested: Dict[str, Any],
                            session: str) -> float:
    """When the request in the marker was cancelled, or 0.0. Pure.

    Cancelled: a "Compaction canceled." row newer than the request, and no
    compaction boundary since (the count `followup_due` compares).
    """
    if requested.get("session") != session:
        return 0.0
    if int(scan.get("compactions") or 0) > int(requested.get("compactions") or 0):
        return 0.0
    at = float(requested.get("at_epoch") or 0)
    return max([c for c in scan.get("cancels") or [] if c > at] or [0.0])


def compaction_attempts(scan: Dict[str, Any], requested: Dict[str, Any],
                        session: str, now: float) -> Tuple[int, float]:
    """(attempts so far, epoch of the first) in the current series. Pure.

    A series ends when a compaction lands, the session changes, or the attempt
    window has passed; a marker from before this field counts as one attempt.
    """
    if (requested.get("session") != session
            or int(scan.get("compactions") or 0) > int(requested.get("compactions") or 0)):
        return 0, now
    at = float(requested.get("at_epoch") or 0)
    first = float(requested.get("first_epoch") or at)
    if now - first >= COMPACT_ATTEMPT_WINDOW_S:
        return 0, now
    return int(requested.get("attempts") or 1), first


def compaction_exhausted(scan: Dict[str, Any], requested: Dict[str, Any],
                         session: str, now: float) -> int:
    """How many cancelled attempts used up the cap, or 0 if it is not spent. Pure."""
    attempts, _ = compaction_attempts(scan, requested, session, now)
    if attempts >= COMPACT_MAX_ATTEMPTS and compaction_cancelled_at(scan, requested, session):
        return attempts
    return 0


def compaction_due(scan: Dict[str, Any], floor: int, requested: Dict[str, Any],
                   session: str, now: float) -> Tuple[bool, str]:
    """Whether to compact this session now, and why not if not. Pure."""
    if not COMPACT_AT:
        return False, "disabled (ORCH_COMPACT_AT=0)"
    threshold = max(COMPACT_AT, recommend_window(floor))
    context = int(scan.get("last") or 0)
    if context < threshold:
        return False, "context %dK is under %dK" % (context // 1000, threshold // 1000)
    events = scan.get("events") or []
    if events and scan.get("calls", 0) - events[-1]["at_call"] < LOOP_CALL_GAP:
        return False, ("last compaction was under %d calls ago; refusing a loop"
                       % LOOP_CALL_GAP)
    cancelled = compaction_cancelled_at(scan, requested, session)
    if cancelled:
        attempts, first = compaction_attempts(scan, requested, session, now)
        if attempts >= COMPACT_MAX_ATTEMPTS:
            return False, ("cancelled %d times; no more attempts for %ds"
                           % (attempts, int(first + COMPACT_ATTEMPT_WINDOW_S - now)))
        wait = cancelled + COMPACT_BACKOFF_S * 2 ** (attempts - 1) - now
        if attempts and wait > 0:
            return False, ("cancelled; retry %d/%d in %ds"
                           % (attempts + 1, COMPACT_MAX_ATTEMPTS, int(wait) + 1))
        return True, ("context %dK is over %dK; previous request was cancelled"
                      % (context // 1000, threshold // 1000))
    if (requested.get("session") == session
            and now - float(requested.get("at_epoch") or 0) < COMPACT_RETRY_S
            and context >= int(requested.get("context") or 0)):
        return False, "already requested %ds ago" % int(now - float(requested["at_epoch"]))
    return True, "context %dK is over %dK" % (context // 1000, threshold // 1000)


def scan_compaction(path: str) -> Dict[str, Any]:
    """Floor, observed window and compaction spacing, from a transcript.

    Streams the file and keeps only aggregates. A boundary appears twice in the
    transcript (the summary message and the boundary metadata); consecutive
    markers with no model call between them collapse to one event, which is why
    `pending` is a latch rather than a counter.

    Calls are deduplicated by `requestId` for the reason given in `read_usage`:
    one response spans several lines. Distances here are quoted in model calls
    and compared against CYCLE_MIN_CALLS, so counting lines made the detector
    roughly twice as tolerant as it reads -- a "15 calls apart" floor was really
    firing near 7.
    """
    calls = 0
    seen_requests: Set[str] = set()
    prev = 0
    first = None
    events: List[Dict[str, Any]] = []
    pending = False
    peak = 0
    cancels: List[float] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"usage"' not in line and "ompact" not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if (row.get("type") == "system"
                        and row.get("subtype") == "local_command"
                        and COMPACT_CANCELED in str(row.get("content") or "")):
                    epoch = _iso_epoch(row.get("timestamp"))
                    if epoch:
                        cancels.append(epoch)
                    continue
                if (row.get("isCompactSummary")
                        or row.get("subtype") == "compact_boundary"):
                    if not pending:
                        pending = True
                        events.append({"at_call": calls, "before": prev,
                                       "after": None})
                    continue
                if row.get("type") != "assistant":
                    continue
                message = row.get("message") or {}
                usage = message.get("usage") or {}
                if not usage:
                    continue
                request_id = row.get("requestId") or message.get("id")
                if request_id:
                    if request_id in seen_requests:
                        continue
                    seen_requests.add(request_id)
                context = ((usage.get("input_tokens") or 0)
                           + (usage.get("cache_creation_input_tokens") or 0)
                           + (usage.get("cache_read_input_tokens") or 0))
                if context < MIN_REAL_CONTEXT:
                    continue
                calls += 1
                peak = max(peak, context)
                if first is None:
                    first = context
                if pending:
                    events[-1]["after"] = context
                    pending = False
                prev = context
    except OSError:
        return {}
    if not calls:
        return {}
    landed = [e["after"] for e in events if e.get("after")]
    # The floor that matters is where a cycle STARTS, so post-compaction beats
    # session-open -- it carries the summary too. Take the worst observed, not
    # the best: a margin computed from the friendliest cycle is not a margin.
    floor = max(landed) if landed else (first or 0)
    return {
        "transcript": path,
        "calls": calls,
        "floor": floor,
        "floor_source": "post-compaction" if landed else "session-open",
        "open_floor": first or 0,
        "peak": peak,
        # Where the harness actually fired, which is the window in effect --
        # more trustworthy than any setting we can read from here.
        "observed_window": max([e["before"] for e in events if e.get("before")]
                               or [0]),
        "events": events,
        "compactions": len(events),
        # When the harness said "Compaction canceled." (epoch seconds): a
        # notification that interrupted the turn the `/compact` was running in.
        "cancels": cancels,
        # The context carried by the most recent call: what the session holds now.
        "last": prev,
    }


def effective_floor(scan: Dict[str, Any]) -> int:
    """The floor the next cycle will actually start from."""
    floor = int(scan.get("floor") or 0)
    if scan.get("floor_source") != "post-compaction":
        floor += SUMMARY_ALLOWANCE
    return floor


def recommend_window(floor: int) -> int:
    want = max(floor * FLOOR_SAFETY_RATIO, WINDOW_SAFE_MIN)
    want = min(max(want, WINDOW_FLOOR), WINDOW_CEILING)
    return int(round(want / 50_000.0) * 50_000)


def compaction_advisories(scan: Dict[str, Any], window: int,
                          floor: int) -> List[str]:
    """Only the two conditions that mean the window is wrong, not merely tight."""
    out = []
    events = scan.get("events", [])
    effective = window or scan.get("observed_window", 0)
    room = effective - floor if effective else 0

    gaps = []
    prev_call = 0
    for event in events:
        gaps.append(event["at_call"] - prev_call)
        prev_call = event["at_call"]
    tight = [g for g in gaps[1:] if g < LOOP_CALL_GAP]
    if tight:
        out.append(
            "COMPACTION LOOP — %d of %d compactions in this session came less "
            "than %d model calls after the previous one. That is not a rotation "
            "cycle, it is a window set too close to this session's floor of "
            "%dK. The window cannot be changed from inside a running session: "
            "stop taking new work, finish the turn, and ROTATE into a fresh "
            "session with the window at %dK (`references/rotation.md`)."
            % (len(tight), len(events), LOOP_CALL_GAP, floor // 1000,
               recommend_window(floor) // 1000)
        )
    elif effective and room < floor * (FLOOR_SAFETY_RATIO - 1):
        out.append(
            "COMPACTION HEADROOM — this session's floor is %dK against a %dK "
            "window, leaving %dK of working room. One large tool result "
            "triggers a compaction, and the next cycle starts from the same "
            "floor. Raise the window to %dK for the next session; nothing can "
            "change it in this one."
            % (floor // 1000, effective // 1000, max(room, 0) // 1000,
               recommend_window(floor) // 1000)
        )
    return out


def _compaction_due(args: argparse.Namespace, repo_key: Optional[str],
                    program: Optional[str]) -> int:
    """`compaction due`: print the `/compact` line to send, or exit 3.
    `compaction followup`: once that compaction has landed, print the prompt
    for the first turn after it -- exactly once -- or exit 3.

    Called by the Paseo plugin at every turn end, so it is silent on stdout
    unless the answer is yes; `--explain` says why on stderr for the plugin log.
    """
    def no(reason: str) -> int:
        if args.explain:
            print("not %s: %s" % ("owed" if args.action == "followup" else "due", reason),
                  file=sys.stderr)
        return 3

    if not (repo_key and program):
        return no("no program for this worktree")
    try:
        claim = _load_claims(repo_key).get(_worktree_key(args.repo)) or {}
    except OrchError:
        claim = {}
    role = claim.get("target")
    if not args.any_role and role not in LONG_LIVED_ROLES:
        return no("inbox claim %r is not a long-lived role" % role)
    path = args.transcript
    if not path and args.session_id:
        path = transcript_for_session(args.session_id, args.repo)
    if not path and role:
        path = _load_json(transcripts_path(repo_key, program)).get(role)
    if not path or not os.path.isfile(path):
        return no("no transcript for this session")
    scan = scan_compaction(path)
    if not scan:
        return no("no model calls in %s" % path)
    record = _load_json(compaction_path(repo_key, program))
    floor = max(effective_floor(scan), int(record.get("floor") or 0))
    marker = os.path.join(program_dir(repo_key, program), "compact-requested.json")
    now = time.time()
    requested = _load_json(marker)
    if args.action == "followup":
        owed, reason = followup_due(scan, requested, path, now)
        if not owed:
            return no(reason)
        try:
            _save_json(marker, {**requested, "followup": "sent", "followup_at": _now()})
        except OSError:
            pass
        if args.explain:
            print("followup: %s" % reason, file=sys.stderr)
        print(compact_followup_prompt())
        return 0
    due, reason = compaction_due(scan, floor, requested, path, now)
    if not due:
        return no(reason)
    try:
        attempts, first = compaction_attempts(scan, requested, path, now)
        _save_json(marker, {"session": path, "context": scan["last"],
                            "compactions": scan["compactions"],
                            "followup": "pending",
                            "attempts": attempts + 1, "first_epoch": first,
                            "at_epoch": now, "at": _now()})
    except OSError:
        pass
    if args.explain:
        print("due: %s" % reason, file=sys.stderr)
    print("/compact " + compact_prompt())
    return 0


def cmd_compaction(args: argparse.Namespace) -> int:
    quiet = getattr(args, "format", "text") == "hook"
    if quiet and args.repo == ".":
        args.repo = _hook_cwd() or args.repo
    try:
        repo_key, _, _ = repo_identity(args.repo)
        program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    except OrchError:
        if quiet:
            return 0
        repo_key, program = None, None

    # `window` answers from the record alone. It is called at session_open,
    # before any transcript for the new session exists, so it must never depend
    # on one. It prints a number only when this worktree SHOULD have a window
    # set, and nothing otherwise -- the whole policy lives here rather than half
    # here and half in a plugin, so there is one place to correct.
    if args.action == "window":
        if not (repo_key and program):
            return 3
        role = None
        try:
            claim = _load_claims(repo_key).get(_worktree_key(args.repo)) or {}
            role = claim.get("target")
        except OrchError:
            role = None
        if not args.any_role and role not in LONG_LIVED_ROLES:
            if args.explain:
                print("no window for this worktree: its inbox claim is %r, "
                      "which is not a long-lived role (%s). A worker's context "
                      "dies with its task, so an early window costs it a "
                      "half-finished task and saves nothing."
                      % (role, ", ".join(LONG_LIVED_ROLES)), file=sys.stderr)
            return 3
        recorded = _load_json(compaction_path(repo_key, program))
        recorded_window = int(recorded.get("window") or 0)
        floor = int(recorded.get("floor") or 0)
        if floor and recorded_window:
            # A measured floor and the window `measure` recorded for it. The
            # recorded window is already >= WINDOW_SAFE_MIN by construction;
            # the clamp keeps a hand-edited record honest.
            window = max(recorded_window, WINDOW_SAFE_MIN)
        else:
            window = WINDOW_BLIND_DEFAULT
        if not window:
            return 3
        window = backstop_window(window)
        print(window)
        if args.explain:
            print("role %r · floor %sK%s · window %dK (%s)"
                  % (role, floor // 1000,
                     " measured" if floor else " (none)",
                     window // 1000,
                     "measured" if floor and recorded_window else "blind"),
                  file=sys.stderr)
        return 0

    if args.action == "prompt":
        print(compact_prompt())
        return 0

    if args.action in ("due", "followup"):
        return _compaction_due(args, repo_key, program)

    path = find_transcript(args)
    if not path:
        if quiet:
            return 0
        raise OrchError("no transcript found; pass --transcript")
    scan = scan_compaction(path)
    if not scan:
        if quiet:
            return 0
        raise OrchError("no model calls found in %s" % path)

    env_window = os.environ.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW")
    window = int(env_window) if (env_window or "").strip().isdigit() else 0
    floor = effective_floor(scan)

    if repo_key and program:
        record = _load_json(compaction_path(repo_key, program))
        # Keep the worst floor ever seen for this program. A floor only grows --
        # skills and MCP servers get added, never removed mid-program -- and a
        # window sized from a lucky low reading is the failure this prevents.
        # A recorded floor is already effective -- the allowance was applied
        # when it was written -- so it goes straight into the max.
        floor = max(floor, int(record.get("floor") or 0))
        _save_json(compaction_path(repo_key, program), {
            "floor": floor,
            "floor_source": scan["floor_source"],
            "floor_is_effective": True,
            "window": recommend_window(floor),
            "observed_window": scan["observed_window"] or record.get("observed_window") or 0,
            "compactions": scan["compactions"],
            "measured_at": _now(),
            "transcript": path,
        })
    recommended = recommend_window(floor)

    advisories = compaction_advisories(scan, window, floor)

    if quiet:
        if not advisories:
            return 0
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": "\n\n".join(advisories) + "\n"}}))
        return 0

    if args.format == "json":
        print(json.dumps({**scan, "effective_floor": floor,
                          "recommended_window": recommended,
                          "env_window": window,
                          "advisories": advisories}, indent=2))
        return 0

    print("transcript   %s" % path)
    print("floor        %dK tokens effective (%s; session-open was %dK%s)"
          % (floor // 1000, scan["floor_source"], scan["open_floor"] // 1000,
             ", + %dK summary allowance" % (SUMMARY_ALLOWANCE // 1000)
             if scan["floor_source"] != "post-compaction" else ""))
    print("peak         %dK tokens over %d model calls"
          % (scan["peak"] // 1000, scan["calls"]))
    print("compactions  %d%s" % (scan["compactions"],
                                 (" · harness fired at ~%dK"
                                  % (scan["observed_window"] // 1000))
                                 if scan["observed_window"] else ""))
    print("window       %s"
          % ("%dK (CLAUDE_CODE_AUTO_COMPACT_WINDOW)" % (window // 1000)
             if window else "not set in this session's environment"))
    print("minimum safe %dK (max of floor x %.1f and the %dK floor this tool "
          "will not go below)"
          % (recommended // 1000, FLOOR_SAFETY_RATIO, WINDOW_SAFE_MIN // 1000))
    if window and window < recommended:
        print("             ^ the window in effect (%dK) is BELOW this."
              % (window // 1000))
    for line in advisories:
        print("\n! %s" % line)
    if not advisories:
        print("\nno advisories: compaction spacing and headroom are healthy.")
    return 0


# --------------------------------------------------------------------------- #
# checkpoints: durable handoff state for a failed worker
# --------------------------------------------------------------------------- #

CHECKPOINT_VERSION = 1


def _agent_name(agent: str) -> str:
    agent = (agent or "").strip()
    if is_placeholder(agent) or not agent or "/" in agent or "\\" in agent:
        raise OrchError("--agent-id must be a non-placeholder id without path separators")
    return agent


def checkpoint_path(repo_key: str, program: str, agent: str) -> str:
    return os.path.join(program_dir(repo_key, program), "checkpoints",
                        _agent_name(agent) + ".json")


def load_checkpoint(repo_key: str, program: str, agent: str) -> Dict[str, Any]:
    path = checkpoint_path(repo_key, program, agent)
    data = _load_json(path)
    if not data:
        raise OrchError(
            "no checkpoint for agent %r. Run `orch checkpoint --agent-id %s` "
            "before recovery." % (agent, agent))
    if data.get("version") != CHECKPOINT_VERSION:
        raise OrchError("checkpoint for %r has unsupported schema version %r"
                        % (agent, data.get("version")))
    return data


def recovery_history_path(repo_key: str, program: str) -> str:
    return os.path.join(program_dir(repo_key, program), "recovery.json")


def load_recovery_history(repo_key: str, program: str) -> Dict[str, Any]:
    data = _load_json(recovery_history_path(repo_key, program))
    if not isinstance(data.get("generations"), list):
        data["generations"] = []
    return data


def _checkpoint_values(values: Optional[List[str]]) -> List[str]:
    result: List[str] = []
    for value in values or []:
        for item in value.split(","):
            item = item.strip()
            if item:
                if is_placeholder(item):
                    raise OrchError("checkpoint list values cannot be placeholders")
                result.append(item)
    return result


def cmd_checkpoint(args: argparse.Namespace) -> int:
    repo_key, _, _ = repo_identity(args.repo)
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    agent = _agent_name(args.agent_id or args.agent)
    completed = (args.completed_step or "").strip()
    following = (args.next_step or "").strip()
    tests = (args.test_state or "").strip()
    prior = _load_json(checkpoint_path(repo_key, program, agent))
    generation = args.generation if args.generation is not None else (
        prior.get("generation", 0) or 0)
    if generation < 1:
        generation = 1
    for name, value in (("completed step", completed),
                        ("next step", following), ("test state", tests)):
        if is_placeholder(value):
            raise OrchError("--%s is required and cannot be a placeholder"
                            % name.replace(" ", "-"))
    data = {
        "version": CHECKPOINT_VERSION,
        "agent_id": agent,
        "program": program,
        "repo_key": repo_key,
        "saved_at": _now(),
        "generation": generation,
        "completed_step": completed,
        "next_step": following,
        "changed_files": _checkpoint_values(args.changed_file),
        "test_state": tests,
        "pending_decisions": _checkpoint_values(args.pending_decision),
        "uncertain_operations": _checkpoint_values(args.uncertain_operation),
    }
    _save_json(checkpoint_path(repo_key, program, agent), data)
    print("checkpoint saved for %s (next: %s)" % (agent, following))
    if data["uncertain_operations"]:
        print("WARNING: uncertain operations are recorded for review only; "
              "none will be replayed.", file=sys.stderr)
    return 0


# --------------------------------------------------------------------------- #
# rotate: replace an agent without leaving a dangling one behind
# --------------------------------------------------------------------------- #
#
# Two facts make self-managed rotation fail, and both are structural rather than
# a matter of remembering to be careful:
#
#   * CLOSE interrupts the turn that calls it. An agent closing itself destroys
#     the turn making the call, so it can never observe the result -- which is
#     why the predecessor is the wrong owner of its own closure, and why the
#     rotation observed in practice left the old agent alive.
#   * The inbox claim is keyed by WORKTREE (see `_worktree_key`). A successor
#     started in a fresh worktree does not inherit the claim; it claims the same
#     target for a second worktree, and both agents then drain one inbox and
#     split its items with no sender able to tell.
#
# So the protocol here inverts ownership -- the SUCCESSOR closes the
# predecessor -- and makes the claim transfer an explicit, checked handover
# rather than a second claim that happens to use the same name.

# How long a rotation may sit unfinished before the turn-end hook calls it out.
ROTATION_STALE_MINUTES = int(os.environ.get("ORCH_ROTATION_STALE", 10))


def rotation_path(repo_key: str, program: str) -> str:
    return os.path.join(program_dir(repo_key, program), "rotation.json")


def load_rotation(repo_key: str, program: str) -> Dict[str, Any]:
    return _load_json(rotation_path(repo_key, program))


def pending_rotation_for(repo_key: str, program: str, target: str
                         ) -> Dict[str, Any]:
    """A rotation whose predecessor owned `target`, or {}."""
    rotation = load_rotation(repo_key, program)
    if rotation.get("state") in ("pending", "claimed") and \
            (rotation.get("from") or {}).get("inbox_target") == target:
        return rotation
    return {}


def _age_minutes(stamp: Any) -> Optional[float]:
    if not isinstance(stamp, str):
        return None
    try:
        then = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - then).total_seconds() / 60.0


def rotation_advisory(rotation: Dict[str, Any]) -> Optional[str]:
    """The dangling-predecessor detector.

    Fires in the successor's session, because that is where someone can act: the
    predecessor is by then either interrupted or not listening.
    """
    if rotation.get("state") not in ("pending", "claimed"):
        return None
    age = _age_minutes(rotation.get("began_at"))
    if age is None or age < ROTATION_STALE_MINUTES:
        return None
    old = rotation.get("from") or {}
    return (
        "ROTATION INCOMPLETE — a rotation away from %r (agent %s) has been open "
        "for %d minutes and its predecessor was never closed. A live "
        "predecessor is a second writer on this program: it still drains the "
        "same inbox and still holds its worktree. Close it, then run "
        "`orch rotate complete --alive <live ids>`; if it is already gone, "
        "`orch rotate complete --assume-none-alive`."
        % (old.get("handle") or "?", (old.get("agent_id") or "-")[:8], age)
    )


def _successor_checklist(rotation: Dict[str, Any]) -> str:
    old = rotation.get("from") or {}
    return "\n".join([
        "Paste this into the successor's first prompt, verbatim:",
        "",
        "  You are replacing agent %s, which is still running and must not stay"
        % (old.get("agent_id") or "<predecessor agent id>"),
        "  running. Before any other work, in this order:",
        "    1. Read the handoff note at %s." % (rotation.get("handoff") or "?"),
        "    2. Load the orchestrating skill, then run:",
        "         orch rotate claim",
        "       It transfers the `%s` inbox to you and refuses if you are in the"
        % (old.get("inbox_target") or "root"),
        "       wrong worktree. Do not run `orch inbox claim` by hand.",
        "    3. CLOSE agent %s (your substrate adapter's CLOSE verb)."
        % (old.get("agent_id") or "<predecessor agent id>"),
        "    4. Run `orch rotate complete --alive <live agent ids>` to prove",
        "       it is gone. Only then start work.",
    ])


def cmd_rotate_begin(args: argparse.Namespace) -> int:
    repo_key, _, _ = repo_identity(args.repo)
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    existing = load_rotation(repo_key, program)
    if existing.get("state") in ("pending", "claimed") and not args.force:
        raise OrchError(
            "a rotation away from %r is already %s (began %s).\n"
            "Two rotations in flight is two successors for one lane. Finish it "
            "with `orch rotate complete`, drop it with `orch rotate abort`, or "
            "pass --force if you know this record is stale."
            % ((existing.get("from") or {}).get("handle"),
               existing.get("state"), existing.get("began_at"))
        )
    handoff = os.path.abspath(os.path.expanduser(args.handoff))
    if not os.path.isfile(handoff) or os.path.getsize(handoff) == 0:
        raise OrchError(
            "handoff note %s does not exist or is empty.\n"
            "The note is the successor's only account of what is in flight that "
            "is not already in the tracker or the plan document, and it must "
            "exist before the successor does -- exactly as a brief must."
            % handoff
        )
    worktree = _worktree_key(args.repo)
    # Deliberately NOT resolve_target(): that prefers ORCH_INBOX_TARGET, which
    # on Paseo is the agent's own id. An agent-id target is not transferable --
    # the successor is a different agent with a different id, so anything queued
    # to the old id becomes unreachable by anyone. The transferable identity is
    # the role-named claim on this worktree, which is why Step 2 claims `root`
    # rather than letting the injected default stand.
    claim = _load_claims(repo_key).get(worktree) or {}
    target = args.handle or claim.get("target")
    env_target = os.environ.get("ORCH_INBOX_TARGET")
    rotation = {
        "state": "pending",
        "began_at": _now(),
        "handoff": handoff,
        "reason": args.reason or "",
        "from": {
            "handle": target or "root",
            "agent_id": args.agent_id,
            "worktree": worktree,
            "inbox_target": target,
        },
    }
    _save_json(rotation_path(repo_key, program), rotation)
    print("rotation recorded: %r -> successor pending (program %s)"
          % (rotation["from"]["handle"], program))
    if not target:
        print("note: this worktree claims no inbox, so there is nothing to "
              "transfer. If you have been draining one, you were reading an "
              "agent-id target from the environment rather than a claim, and "
              "it cannot be transferred -- claim a role name first:\n"
              "  orch inbox claim --as root")
    elif env_target and env_target != target:
        log, cursor = inbox_paths(repo_key, program, env_target)
        orphaned, _ = _read_pending(log, cursor)
        print("WARNING: you also drain %r from ORCH_INBOX_TARGET, and that "
              "target is your own agent id -- it does NOT follow a rotation.\n"
              "%s\n"
              % (env_target,
                 ("%d item%s queued there will be unreachable once you are "
                  "closed. Re-send them to %r before spawning."
                  % (len(orphaned), "" if len(orphaned) == 1 else "s", target))
                 if orphaned else
                 "Nothing is queued there now, so nothing is lost -- but tell "
                 "senders to address %r from here on." % target))
    print("\nSPAWN the successor in THIS worktree (%s) and, on Paseo, in this\n"
          "agent's own workspace -- the inbox claim is keyed by worktree, so a\n"
          "successor elsewhere splits the inbox instead of inheriting it, and\n"
          "the same workspace is also what puts it where the old tab was.\n"
          % worktree)
    print(_successor_checklist(rotation))
    print("\nAfter spawning, do nothing further. Your closure is the "
          "successor's job: CLOSE interrupts the turn that calls it, so you "
          "cannot close yourself and observe that it worked.")
    return 0


def cmd_recover(args: argparse.Namespace) -> int:
    """Create or adopt the one replacement obligation for a failed agent."""
    repo_key, _, _ = repo_identity(args.repo)
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    agent = _agent_name(args.agent)
    checkpoint = load_checkpoint(repo_key, program, agent)
    generation = checkpoint.get("generation")
    if not isinstance(generation, int) or generation < 1:
        raise OrchError("checkpoint for %r has no valid recovery generation" % agent)
    existing = load_rotation(repo_key, program)
    active = existing.get("state") in ("pending", "claimed")
    if active:
        old = existing.get("from") or {}
        if (existing.get("recovery") and old.get("agent_id") == agent
                and existing.get("generation") == generation):
            known = existing.get("successor_agent_id")
            requested = (args.successor_id or "").strip()
            if requested and known and requested != known:
                raise OrchError(
                    "recovery generation %d already has successor %r; refusing "
                    "duplicate successor %r" % (generation, known, requested))
            if requested and not known:
                existing["successor_agent_id"] = _agent_name(requested)
                _save_json(rotation_path(repo_key, program), existing)
            print("adopted recovery generation %d for failed agent %s"
                  % (generation, agent))
            print(_successor_checklist(existing))
            return 0
        raise OrchError(
            "a rotation/recovery is already active for %r (generation %r). "
            "Complete or abort it before recovering another failure."
            % ((existing.get("from") or {}).get("agent_id"),
               existing.get("generation")))

    history = load_recovery_history(repo_key, program)
    prior = next((item for item in history["generations"]
                  if item.get("agent_id") == agent
                  and item.get("generation") == generation), None)
    if prior:
        if prior.get("state") == "complete":
            print("recovery generation %d for %s is already complete"
                  % (generation, agent))
            return 0
        raise OrchError(
            "recovery generation %d for %s already has an obligation (%s); "
            "use `orch rotate status` or `orch rotate abort`, not a second "
            "successor" % (generation, agent, prior.get("state", "active")))

    worktree = _worktree_key(args.repo)
    claims = _load_claims(repo_key)
    claim = claims.get(worktree) or {}
    target = args.handle or claim.get("target")
    handoff = checkpoint_path(repo_key, program, agent)
    rotation = {
        "state": "pending",
        "recovery": True,
        "generation": generation,
        "began_at": _now(),
        "handoff": handoff,
        "reason": "post-failure recovery",
        "checkpoint": checkpoint_path(repo_key, program, agent),
        "successor_agent_id": (_agent_name(args.successor_id)
                               if args.successor_id else None),
        "from": {
            "handle": target or "root",
            "agent_id": agent,
            "worktree": worktree,
            "inbox_target": target,
        },
    }
    _save_json(rotation_path(repo_key, program), rotation)
    history["generations"].append({
        "agent_id": agent,
        "generation": generation,
        "state": "active",
        "successor_agent_id": rotation["successor_agent_id"],
        "at": _now(),
    })
    _save_json(recovery_history_path(repo_key, program), history)
    print("recovery generation %d recorded for failed agent %s"
          % (generation, agent))
    print("The checkpoint says: completed %s; next %s; tests %s."
          % (checkpoint["completed_step"], checkpoint["next_step"],
             checkpoint["test_state"]))
    if checkpoint.get("uncertain_operations"):
        print("DO NOT replay uncertain operations: %s"
              % "; ".join(checkpoint["uncertain_operations"]))
    if checkpoint.get("pending_decisions"):
        print("Pending decisions: %s"
              % "; ".join(checkpoint["pending_decisions"]))
    print(_successor_checklist(rotation))
    return 0


def cmd_rotate_claim(args: argparse.Namespace) -> int:
    repo_key, _, _ = repo_identity(args.repo)
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    rotation = load_rotation(repo_key, program)
    if rotation.get("state") not in ("pending", "claimed"):
        raise OrchError(
            "no rotation is pending for program %r.\n"
            "If you are a fresh orchestrator rather than a successor, claim "
            "your inbox the ordinary way: `orch inbox claim --as root`."
            % program
        )
    old = rotation.get("from") or {}
    here = _worktree_key(args.repo)
    if old.get("worktree") and os.path.realpath(old["worktree"]) != here \
            and not args.force_different_worktree:
        raise OrchError(
            "this rotation's predecessor ran in\n  %s\nbut you are in\n  %s\n"
            "The inbox claim is keyed by worktree, so claiming from here would "
            "leave two worktrees claiming %r -- and while the predecessor "
            "lives, both drain it and split its items with no sender able to "
            "tell. Start the successor in the predecessor's worktree, or pass "
            "--force-different-worktree if you have already closed the "
            "predecessor and accept that queued items may have been split."
            % (old["worktree"], here, old.get("inbox_target"))
        )
    target = old.get("inbox_target")
    if target:
        # Drop the predecessor's claim first. A takeover that adds a claim
        # without removing one is the duplicate-drain bug, not a transfer.
        claims = _load_claims(repo_key)
        for worktree in [w for w, c in claims.items()
                         if c.get("target") == target and w != here]:
            claims.pop(worktree, None)
        claims[here] = {"target": target, "program": program, "at": _now(),
                        "rotated_from": old.get("worktree")}
        _write_claims(repo_key, claims)
        log, cursor = inbox_paths(repo_key, program, target)
        pending, _ = _read_pending(log, cursor)
        print("inbox %r transferred to %s (%d item%s still queued)"
              % (target, here, len(pending), "" if len(pending) == 1 else "s"))
    # Wakes transfer with the inbox target, which means they transfer
    # silently. Naming them here is the successor's only chance to learn it
    # inherited a heartbeat -- an unannounced one is a loop nobody owns.
    wake = load_wake(repo_key, program)
    inherited = [w for w in wake["wakes"].values()
                 if not w.get("owner") or w.get("owner") == target]
    if inherited:
        refs = open_entry_refs(repo_key, program)
        print("\ninherited %d wake%s — each fires into your session now:"
              % (len(inherited), "" if len(inherited) == 1 else "s"))
        for item in sorted(inherited, key=lambda w: w.get("id") or ""):
            print("  " + _wake_render(item, refs))

    rotation["state"] = "claimed"
    rotation["claimed_at"] = _now()
    rotation["successor_worktree"] = here
    _save_json(rotation_path(repo_key, program), rotation)
    print("\nStill outstanding: CLOSE agent %s, then "
          "`orch rotate complete --alive <live agent ids>`.\n"
          "Until that runs, the predecessor is a second writer on this program."
          % (old.get("agent_id") or "<predecessor>"))
    return 0


def cmd_rotate_complete(args: argparse.Namespace) -> int:
    repo_key, _, _ = repo_identity(args.repo)
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    rotation = load_rotation(repo_key, program)
    if rotation.get("state") not in ("pending", "claimed"):
        print("no rotation in flight for %s" % program)
        return 0
    old = rotation.get("from") or {}
    agent = old.get("agent_id")
    alive = {a.strip() for a in (args.alive or "").split(",") if a.strip()}
    if not alive and not args.assume_none_alive:
        raise OrchError(
            "pass --alive <id,id,...> with the substrate's live agent ids, or "
            "--assume-none-alive.\n"
            "This is the one check that the predecessor is actually gone, and "
            "its own report cannot supply it: CLOSE interrupts the turn that "
            "calls it, so a predecessor never reports its own closure."
        )
    if agent and agent in alive:
        raise OrchError(
            "predecessor %s is still in the live set. Closing it is the point "
            "of the rotation -- a live predecessor still drains %r and still "
            "holds %s. CLOSE it, re-derive the live set, and run this again."
            % (agent[:8], old.get("inbox_target"), old.get("worktree"))
        )
    if rotation.get("recovery"):
        history = load_recovery_history(repo_key, program)
        for item in history["generations"]:
            if (item.get("agent_id") == agent
                    and item.get("generation") == rotation.get("generation")):
                item["state"] = "complete"
                item["completed_at"] = _now()
                item["successor_agent_id"] = rotation.get("successor_agent_id")
        _save_json(recovery_history_path(repo_key, program), history)
    os.unlink(rotation_path(repo_key, program))
    print("rotation complete: %r replaced, predecessor %s confirmed gone"
          % (old.get("handle"), (agent or "-")[:8]))
    return 0


def cmd_rotate_status(args: argparse.Namespace) -> int:
    repo_key, _, _ = repo_identity(args.repo)
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    rotation = load_rotation(repo_key, program)
    if rotation.get("state") not in ("pending", "claimed"):
        print("no rotation in flight for %s" % program)
        return 3
    old = rotation.get("from") or {}
    print("rotation %s since %s" % (rotation["state"], rotation.get("began_at")))
    print("  from      %s (agent %s)" % (old.get("handle"),
                                         (old.get("agent_id") or "-")[:8]))
    print("  worktree  %s" % old.get("worktree"))
    print("  inbox     %s" % old.get("inbox_target"))
    print("  handoff   %s" % rotation.get("handoff"))
    advisory = rotation_advisory(rotation)
    if advisory:
        print("\n! %s" % advisory)
    return 0


def cmd_rotate_abort(args: argparse.Namespace) -> int:
    repo_key, _, _ = repo_identity(args.repo)
    program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    path = rotation_path(repo_key, program)
    if os.path.exists(path):
        os.unlink(path)
    print("rotation record cleared for %s. The predecessor keeps its inbox "
          "claim; nothing was closed." % program)
    return 0



# --------------------------------------------------------------------------- #
# wakes -- a heartbeat's lifetime is the lifetime of the lanes it insures
# --------------------------------------------------------------------------- #

# Why this exists. An orchestrator set a liveness heartbeat while lanes were
# running, then kept it after the last lane closed. Every firing re-derived
# state, found no worker, and returned -- each tick individually defensible,
# the waste visible only ACROSS ticks, which is the one view a per-turn agent
# never gets for free. Two consecutive no-change turn ends with nothing running
# is the tell, so the count lives on disk beside the tracker rather than in a
# context that compaction throws away.
WAKE_IDLE_TICKS = 2

# An `external:` wake insures something the tracker cannot see -- a CI run, a
# human's own build. It is exempt from the nothing-to-insure rule, because that
# rule would otherwise have no escape hatch. The exemption buys a staleness
# clock instead: nothing else would ever retire it.
WAKE_EXTERNAL_STALE_MINUTES = 120

# `heartbeat` prompts YOU on a cadence; `schedule` spawns a FRESH WORKER per
# firing. Reaching for the second when you wanted the first silently multiplies
# workers, so the kind is recorded and echoed back rather than assumed.
WAKE_KINDS = ("heartbeat", "schedule")


def wake_path(repo_key: str, program: str) -> str:
    return os.path.join(program_dir(repo_key, program), "wake.json")


def load_wake(repo_key: str, program: str) -> Dict[str, Any]:
    data = _load_json(wake_path(repo_key, program))
    data.setdefault("wakes", {})
    data.setdefault("idle_ticks", 0)
    data.setdefault("armed", False)
    data.setdefault("last_advised_tick", 0)
    if not isinstance(data["wakes"], dict):
        data["wakes"] = {}
    return data


def save_wake(repo_key: str, program: str, data: Dict[str, Any]) -> None:
    _save_json(wake_path(repo_key, program), data)


def open_entry_refs(repo_key: str, program: str) -> Set[str]:
    """Every open entry in the program, as `tracker:entry`.

    Qualified by tracker because `e1` exists in `root` and in `root.1` and they
    are different lanes -- an unqualified match would keep a parent's heartbeat
    alive on the strength of a child's unrelated entry.
    """
    refs: Set[str] = set()
    try:
        trackers = _read_all_trackers(repo_key, program, True, "root")
    except OrchError:
        return refs
    for name, data in trackers:
        for entry in data.get("entries", []):
            refs.add("%s:%s" % (name, entry["entry"]))
    return refs


def _parse_insures(raw: str, tracker: str, open_refs: Set[str]) -> List[str]:
    """Normalise `--insures` into qualified refs, rejecting what insures nothing.

    A wake registered against a lane that is already closed is the bug this
    whole record exists to catch, arriving one step earlier -- so it is refused
    at registration rather than reported two ticks later.
    """
    items = [p.strip() for p in raw.split(",") if p.strip()]
    if not items:
        raise OrchError("--insures needs at least one lane or `external:<what>`")
    out: List[str] = []
    for item in items:
        if item.startswith("external:"):
            if is_placeholder(item[len("external:"):]):
                raise OrchError(
                    "`external:` needs to name the thing being watched, e.g. "
                    "`external:ci run 7781`. An unnamed external wake is one "
                    "nobody can ever decide to retire."
                )
            out.append(item)
            continue
        ref = item if ":" in item else "%s:%s" % (tracker, item)
        if ref not in open_refs:
            raise OrchError(
                "%s is not an open entry, so a wake registered against it "
                "insures nothing and will fire forever.\nOpen entries: %s\n"
                "If it watches something the tracker cannot see, say so: "
                "--insures 'external:<what>'."
                % (ref, ", ".join(sorted(open_refs)) or "(none)")
            )
        out.append(ref)
    return out


def _wake_live_lanes(wake: Dict[str, Any], open_refs: Set[str]) -> List[str]:
    return [r for r in wake.get("insures", [])
            if not r.startswith("external:") and r in open_refs]


def _wake_is_external(wake: Dict[str, Any]) -> bool:
    insures = wake.get("insures", [])
    return bool(insures) and all(r.startswith("external:") for r in insures)


def _wake_held(data: Dict[str, Any]) -> Optional[float]:
    """Minutes of hold remaining, or None."""
    until = data.get("hold_until")
    if not isinstance(until, str):
        return None
    age = _age_minutes(until)
    return None if age is None or age >= 0 else -age


def _claimed_target(repo_key: str, args: argparse.Namespace) -> Optional[str]:
    """The inbox target this WORKTREE claimed -- never the env fallback.

    Gating the idle detector on a claim is what keeps it off workers. An agent
    that ran `orch inbox claim` is a driver by construction; the environment
    variable is injected into every agent the substrate spawns, so trusting it
    would have every worker in the program counting the same idle ticks and
    reporting the same loop.
    """
    try:
        claim = _load_claims(repo_key).get(_worktree_key(args.repo))
    except (OrchError, OSError):
        return None
    return (claim or {}).get("target")


def wake_advisories(data: Dict[str, Any], open_refs: Set[str], ticks: int,
                    viewer: Optional[str], idle_eligible: bool) -> List[str]:
    """Advisories for every wake in the program, plus the unregistered case.

    Deliberately NOT filtered by owner. An earlier cut only reported a wake to
    the agent whose inbox target matched its `owner`, which silenced the
    detector in precisely the case it was built for -- an inherited or
    env-owned heartbeat nobody recognises as theirs. An orphaned wake is
    unambiguous waste whoever is looking at it, so it is always reported, with
    its owner named so a worker knows to escalate rather than delete.
    """
    lines: List[str] = []
    for wake in sorted(data["wakes"].values(), key=lambda w: w.get("id") or ""):
        wid = wake.get("id")
        if _wake_is_external(wake):
            age = _age_minutes(wake.get("created_at"))
            if age is not None and age >= WAKE_EXTERNAL_STALE_MINUTES:
                lines.append(
                    "WAKE STALE — %s %s has been watching %s for %d minutes. "
                    "Confirm that thing still exists and still needs watching; "
                    "if it does not, delete it at the substrate and run "
                    "`orch wake clear --id %s`."
                    % (wake.get("kind", "heartbeat"), wid,
                       ", ".join(wake.get("insures", [])), age, wid))
            continue
        if _wake_live_lanes(wake, open_refs):
            continue
        owner = wake.get("owner")
        theirs = bool(owner) and bool(viewer) and owner != viewer
        lines.append(
            "WAKE ORPHANED — %s %s insured %s, and none of those lanes is open. "
            "There is no running worker, so there is no finish-notification "
            "that could go missing: nothing is left to insure, and every firing "
            "from here is a no-change tick.%s\n%s"
            % (wake.get("kind", "heartbeat"), wid,
               ", ".join(wake.get("insures", [])),
               ("\nThis is turn end %d with nothing running. You are the loop."
                % ticks) if ticks >= WAKE_IDLE_TICKS else "",
               ("It fires into `%s`, not into you — send it there with "
                "`orch inbox send --to %s` rather than deleting another "
                "agent's wake." % (owner, owner)) if theirs else
               ("Delete it at the substrate now (your adapter's WAKE verb), "
                "then `orch wake clear --id %s`. If it is really watching "
                "something outside the tracker, re-register it as "
                "`--insures 'external:<what>'`." % wid)))

    # The unregistered case. A wake this tool never heard of is invisible, so
    # the only evidence is the shape the RCA named: consecutive no-change turn
    # ends with an empty roster. Armed only after the program's first close, so
    # a pre-dispatch conversation with the human never trips it.
    if idle_eligible and not data["wakes"] and ticks >= WAKE_IDLE_TICKS and \
            ticks - data.get("last_advised_tick", 0) >= WAKE_IDLE_TICKS:
        lines.append(
            "IDLE LOOP — %d consecutive turn ends with no open dispatch in this "
            "program. If a heartbeat or schedule is waking you, it is insuring "
            "work that has already landed: delete it at the substrate now. If "
            "you are working with the human directly, silence this with "
            "`orch wake hold --minutes 60 --reason '<why>'`; if you keep a wake, "
            "register it with `orch wake register` so its teardown is tracked."
            % ticks)
        data["last_advised_tick"] = ticks
    return lines


def arm_wake_ticks(repo_key: str, program: str) -> None:
    """Arm the idle detector on the program's first close.

    Before anything has closed, an empty roster means work has not started; the
    loop this detects only exists after work has finished. Best effort: failing
    to arm a detector must never fail a close.
    """
    try:
        data = load_wake(repo_key, program)
        if data.get("armed"):
            return
        data["armed"] = True
        data["armed_at"] = _now()
        save_wake(repo_key, program, data)
    except (OSError, ValueError):
        pass


def wake_close_obligations(repo_key: str, program: str, tracker: str,
                           entry: str, remaining: int) -> List[str]:
    """What closing this entry owes the wakes that insured it.

    This belongs to CLOSE and not to separate housekeeping: the moment a lane
    stops running is the moment its insurance stops insuring anything, and it
    is the last moment an agent is reliably looking.
    """
    try:
        data = load_wake(repo_key, program)
    except (OSError, ValueError):
        return []
    ref = "%s:%s" % (tracker, entry)
    open_refs = open_entry_refs(repo_key, program)
    lines: List[str] = []
    for wake in sorted(data["wakes"].values(), key=lambda w: w.get("id") or ""):
        if ref not in wake.get("insures", []):
            continue
        live = _wake_live_lanes(wake, open_refs)
        if live:
            lines.append("NOTE: %s %s still insures %s."
                         % (wake.get("kind", "heartbeat"), wake.get("id"),
                            ", ".join(live)))
            continue
        lines.append(
            "TEARDOWN: %s %s insured %s and has nothing left to insure. Delete "
            "it at the substrate NOW, then `orch wake clear --id %s`. A "
            "heartbeat that outlives its lanes is a loop, not insurance."
            % (wake.get("kind", "heartbeat"), wake.get("id"), ref,
               wake.get("id")))
    if not remaining and not data["wakes"]:
        lines.append(
            "NOTE: no open dispatches remain. If any heartbeat or schedule is "
            "still set to wake you, delete it now — there is no worker left "
            "whose finish-notification could go missing.")
    return lines


def _wake_render(wake: Dict[str, Any], open_refs: Set[str]) -> str:
    if _wake_is_external(wake):
        state = "external"
    else:
        live = _wake_live_lanes(wake, open_refs)
        state = ("insures %s" % ", ".join(live)) if live else "ORPHANED"
    return "  ".join(filter(None, [
        str(wake.get("id")),
        wake.get("kind", "heartbeat"),
        "owner=%s" % (wake.get("owner") or "-"),
        state,
        wake.get("note") or "",
    ]))


def cmd_wake(args: argparse.Namespace) -> int:
    action = args.wake_action
    quiet = getattr(args, "format", "text") == "hook"
    if quiet and args.repo == ".":
        args.repo = _hook_cwd() or args.repo
    try:
        repo_key, _, _ = repo_identity(args.repo)
        program = resolve_program(repo_key, args.program, getattr(args, "repo", "."))
    except OrchError:
        if quiet:
            return 0
        raise
    data = load_wake(repo_key, program)
    open_refs = open_entry_refs(repo_key, program)
    try:
        _, target = resolve_target(args, repo_key)
    except OrchError:
        target = None

    if action == "register":
        insures = _parse_insures(args.insures,
                                 getattr(args, "tracker", "root") or "root",
                                 open_refs)
        existing = data["wakes"].get(args.id, {})
        data["wakes"][args.id] = {
            "id": args.id,
            "kind": args.kind,
            "insures": insures,
            "owner": args.owner or target,
            "note": args.note or existing.get("note"),
            "created_at": existing.get("created_at") or _now(),
            "updated_at": _now(),
        }
        data["idle_ticks"] = 0
        save_wake(repo_key, program, data)
        print("registered %s %s insuring %s"
              % (args.kind, args.id, ", ".join(insures)))
        print("Its lifetime is now the lifetime of those lanes: `orch close` "
              "will tell you when it has nothing left to insure.", file=sys.stderr)
        return 0

    if action == "clear":
        if args.id not in data["wakes"]:
            raise OrchError(
                "no wake %r registered. Registered: %s"
                % (args.id, ", ".join(sorted(data["wakes"])) or "(none)"))
        gone = data["wakes"].pop(args.id)
        data["idle_ticks"] = 0
        data["last_advised_tick"] = 0
        save_wake(repo_key, program, data)
        print("forgot %s %s (insured %s)%s"
              % (gone.get("kind", "heartbeat"), args.id,
                 ", ".join(gone.get("insures", [])),
                 (": " + args.reason) if args.reason else ""))
        print("This forgets the RECORD only. If you have not deleted it at the "
              "substrate, it is still firing.", file=sys.stderr)
        return 0

    if action == "hold":
        if args.clear:
            data.pop("hold_until", None)
            data.pop("hold_reason", None)
            save_wake(repo_key, program, data)
            print("hold cleared")
            return 0
        if not args.reason or is_placeholder(args.reason):
            raise OrchError(
                "--reason is required. A hold suppresses the one detector that "
                "sees across ticks, so what it is waiting for has to be "
                "written down where the next session can read it."
            )
        until = datetime.now(timezone.utc) + timedelta(minutes=args.minutes)
        data["hold_until"] = until.isoformat()
        data["hold_reason"] = args.reason
        data["idle_ticks"] = 0
        save_wake(repo_key, program, data)
        print("idle advisories held for %d minutes (until %s): %s"
              % (args.minutes, until.isoformat(timespec="minutes"), args.reason))
        return 0

    if action == "list":
        wakes = sorted(data["wakes"].values(), key=lambda w: w.get("id") or "")
        if args.json:
            print(json.dumps({"wakes": wakes, "idle_ticks": data["idle_ticks"],
                              "armed": data["armed"],
                              "hold_until": data.get("hold_until")}, indent=2))
            return 0
        if not wakes:
            print("no wakes registered for program %r" % program)
        for wake in wakes:
            print(_wake_render(wake, open_refs))
        held = _wake_held(data)
        if held:
            print("hold: %d more minutes — %s"
                  % (held, data.get("hold_reason") or "?"))
        print("%d consecutive turn end%s with nothing running%s"
              % (data["idle_ticks"], "" if data["idle_ticks"] == 1 else "s",
                 "" if data["armed"] else " (detector not armed: nothing has "
                 "closed in this program yet)"))
        return 0

    # check -- the turn-end detector
    held = _wake_held(data)
    claimed = _claimed_target(repo_key, args)
    # The counter has exactly one writer: the agent that claimed this program's
    # inbox. An agent that is not that writer must be INERT toward it, not
    # merely quiet -- an earlier cut let any worker's turn end take the else
    # branch and reset the count, which would have erased the only evidence
    # that spans ticks and reintroduced the blind spot through a side door.
    if claimed and not held:
        if data["armed"] and not open_refs:
            data["idle_ticks"] = data.get("idle_ticks", 0) + 1
        else:
            data["idle_ticks"] = 0
            data["last_advised_tick"] = 0
        data["last_tick"] = _now()
    lines = [] if held else wake_advisories(
        data, open_refs, data["idle_ticks"], claimed or target,
        idle_eligible=bool(claimed))
    if claimed and not held:
        try:
            save_wake(repo_key, program, data)
        except OSError:
            pass
    if not lines:
        return 0 if quiet else 3
    text = "\n\n".join(lines) + "\n"
    if quiet:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "Stop", "additionalContext": text}}))
    else:
        print(text, end="")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="orch",
        description="Dispatch tracker for the orchestrating skill.",
    )
    p.add_argument("--repo", default=".",
                   help="any path inside the repository (default: cwd)")
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp: argparse.ArgumentParser, tracker_default: str = "root") -> None:
        sp.add_argument("--program", help="program name (discovered if omitted)")
        sp.add_argument("--tracker", default=tracker_default,
                        help="tracker id (default: %s)" % tracker_default)

    sp = sub.add_parser("programs", help="list programs for this repo")
    sp.set_defaults(func=cmd_programs)

    sp = sub.add_parser("permissions",
                        help="check the one read a worker needs to start")
    sp.add_argument("--install", action="store_true",
                    help="add the rule to your Claude settings")
    sp.set_defaults(func=cmd_permissions)

    sp = sub.add_parser("open", help="record a dispatch from its brief")
    sp.add_argument("--brief", required=True, help="path to the brief file")
    sp.add_argument("--agent-id", help="omit when recording before the spawn")
    sp.add_argument("--workspace-id",
                    help="substrate handle for the container this lane runs in "
                         "(a Paseo workspace id); close names it back for "
                         "reclamation")
    sp.add_argument("--mode",
                    help="session mode to spawn with (default: %s; brief front "
                         "matter `mode` overrides that)" % WORKER_MODE_DEFAULT)
    sp.add_argument("--ask-mode-ok", action="store_true",
                    help="allow a mode that stops to ask a human")
    sp.add_argument("--over-fanout", action="store_true",
                    help="dispatch past the %d-lane ceiling (ORCH_FANOUT_MAX)"
                         % FANOUT_MAX)
    sp.add_argument("--over-budget", action="store_true",
                    help="dispatch past the program budget reservation gate")
    sp.add_argument("--model", help="model RUNG, not a name: one of %s "
                                    "(default: the archetype's start; brief "
                                    "front matter `model` overrides that)"
                                    % ", ".join(MODEL_RUNGS))
    sp.add_argument("--effort", help="relative effort, one of %s (default: the "
                                     "archetype's)" % ", ".join(EFFORT_LEVELS))
    sp.add_argument("--long-context", action="store_true",
                    help="spawn a long-context variant; an escalation like any")
    sp.add_argument("--model-reason",
                    help="the signal that justifies starting above the "
                         "archetype's rung or effort")
    sp.add_argument("--evidence",
                    help="where that signal is: field:<brief field>, "
                         "entry:<id>, or a path")
    sp.add_argument("--author-family", action="append",
                    help="for a reviewer: the family of what it reviews, whose "
                         "whole lineage is excluded; repeat it, or comma-separate, "
                         "for several authors")
    sp.add_argument("--same-family-ok", metavar="REASON",
                    help="let a reviewer share the author's lineage, on record")
    common(sp)
    sp.set_defaults(func=cmd_open)

    sp = sub.add_parser("update", help="update an open entry")
    sp.add_argument("entry", help="entry id or agent id")
    sp.add_argument("--agent-id")
    sp.add_argument("--session-name")
    sp.add_argument("--workspace-id",
                    help="the container this lane runs in, once the spawn has "
                         "minted it")
    sp.add_argument("--mode", help="the session mode the agent is actually in")
    sp.add_argument("--model",
                    help="correct a mis-recorded rung, one of %s; to RAISE one, "
                         "use `orch escalate`" % ", ".join(MODEL_RUNGS))
    sp.add_argument("--spawned-model",
                    help="record the model actually spawned, where no spawn "
                         "guard hook ran")
    sp.add_argument("--status", choices=STATUSES)
    sp.add_argument("--pending-message",
                    help="message to deliver when the worker next goes idle")
    sp.add_argument("--note")
    common(sp)
    sp.set_defaults(func=cmd_update)

    sp = sub.add_parser("mint-child",
                        help="allocate a child tracker id for a sub-orchestrator")
    sp.add_argument("entry")
    common(sp)
    sp.set_defaults(func=cmd_mint_child)

    sp = sub.add_parser("close", help="delete a consumed entry")
    sp.add_argument("entry")
    sp.add_argument("--consumed", help="what happened to the output")
    sp.add_argument("--untracked", metavar="REASON",
                    help="close a track-linked entry without advancing its "
                         "items; recorded as an override")
    common(sp)
    sp.set_defaults(func=cmd_close)

    sp = sub.add_parser("consume",
                        help="verify evidence, advance agent-track targets, close")
    sp.add_argument("entry")
    sp.add_argument("--consumed", help="what happened to the output")
    sp.add_argument("--evidence", action="append",
                    help="commit:<repo>@<sha>[,on=<ref>] or file:<abs path>; repeatable")
    sp.add_argument("--no-notify", action="store_true",
                    help="do not fire agent-track notifiers on the advance")
    sp.add_argument("--skip-target", action="append",
                    help="track id to resolve without advancing; needs --reason")
    sp.add_argument("--reason", help="why the skipped targets should not move")
    common(sp)
    sp.set_defaults(func=cmd_consume)

    sp = sub.add_parser("audit", help="report checkpoint, consumption and binding "
                                      "problems; exit 1 if any")
    sp.add_argument("--json", action="store_true")
    common(sp)
    sp.set_defaults(func=cmd_audit)

    sp = sub.add_parser("stop-check",
                        help="turn-end adherence check; a Stop hook, blocks at strict")
    sp.add_argument("--format", choices=("text", "hook"), default="text")
    common(sp)
    sp.set_defaults(func=cmd_stop_check)

    sp = sub.add_parser("policy", help="show or set the adherence level "
                                       "(off, warn, strict)")
    sp.add_argument("level", nargs="?", help="off, warn or strict; omit to show")
    common(sp)
    sp.set_defaults(func=cmd_policy)

    sp = sub.add_parser("roster", help="print open entries")
    sp.add_argument("--recursive", action="store_true",
                    help="include sub-orchestrator trackers")
    sp.add_argument("--json", action="store_true")
    common(sp)
    sp.set_defaults(func=cmd_roster)

    sp = sub.add_parser("render", help="print open entries as markdown")
    sp.add_argument("--recursive", action="store_true")
    common(sp)
    sp.set_defaults(func=cmd_render)

    sp = sub.add_parser("whoami",
                        help="recover a sub-orchestrator tracker id by worktree")
    sp.add_argument("--worktree")
    common(sp)
    sp.set_defaults(func=cmd_whoami)

    sp = sub.add_parser("prune", help="drop entries whose agent is gone")
    sp.add_argument("--alive", help="comma-separated live agent ids")
    sp.add_argument("--assume-none-alive", action="store_true")
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--recursive", action="store_true")
    common(sp)
    sp.set_defaults(func=cmd_prune)

    sp = sub.add_parser("inbox", help="queued input for a running agent")
    isub = sp.add_subparsers(dest="inbox_command", required=True)

    ip = isub.add_parser("claim",
                         help="record that this worktree drains a given target")
    ip.add_argument("--as", dest="target", required=True,
                    help="inbox name this agent answers to, e.g. root")
    ip.add_argument("--program")
    ip.add_argument("--force", action="store_true",
                    help="override an existing claim on this worktree")
    ip.set_defaults(func=cmd_inbox_claim)

    ip = isub.add_parser("release",
                         help="remove one explicitly identified inbox claim")
    ip.add_argument("--worktree", required=True,
                    help="worktree path whose claim is being released")
    ip.add_argument("--as", dest="target", required=True,
                    help="inbox target recorded by that worktree claim")
    ip.add_argument("--program",
                    help="require the claim to belong to this program")
    ip.set_defaults(func=cmd_inbox_release)

    ip = isub.add_parser("send", help="append one item to a target's inbox")
    ip.add_argument("--to", required=True)
    ip.add_argument("--body", required=True)
    ip.add_argument("--kind", default="fyi", choices=INBOX_KINDS)
    ip.add_argument("--ref", help="tracker entry or item this concerns")
    ip.add_argument("--from", dest="sender")
    ip.add_argument("--program")
    ip.add_argument("--quiet", action="store_true")
    ip.set_defaults(func=cmd_inbox_send)

    ip = isub.add_parser("peek",
                         help="report pending count; exit 3 when empty")
    ip.add_argument("--to")
    ip.add_argument("--program")
    ip.add_argument("--quiet", action="store_true")
    ip.set_defaults(func=cmd_inbox_peek)

    ip = isub.add_parser("drain",
                         help="print pending items and mark them delivered")
    ip.add_argument("--to")
    ip.add_argument("--program")
    ip.add_argument("--format", default="text",
                    choices=("text", "json", "hook"))
    ip.set_defaults(func=cmd_inbox_drain)

    ip = isub.add_parser("list", help="show the inbox log")
    ip.add_argument("--to")
    ip.add_argument("--program")
    ip.add_argument("--all", action="store_true",
                    help="include already-delivered items")
    ip.set_defaults(func=cmd_inbox_list)

    sp = sub.add_parser("cost", help="what this session is spending, and why")
    sp.add_argument("--transcript", help="harness transcript (found if omitted)")
    sp.add_argument("--for", dest="for_target",
                    help="another agent's inbox target, e.g. root, whose "
                         "transcript was recorded by its own hook")
    sp.add_argument("--to", help=argparse.SUPPRESS)
    sp.add_argument("--program")
    sp.add_argument("--format", default="text", choices=("text", "json", "hook"))
    sp.set_defaults(func=cmd_cost)

    sp = sub.add_parser("resume",
                        help="print orchestration state re-derived from disk")
    sp.add_argument("--program")
    sp.add_argument("--tracker", default="root")
    sp.add_argument("--to", help=argparse.SUPPRESS)
    sp.add_argument("--format", default="text", choices=("text", "hook"))
    sp.set_defaults(func=cmd_resume)

    sp = sub.add_parser("frontdesk",
                        help="record which inbox target relays the human")
    sp.add_argument("--set", dest="target")
    sp.add_argument("--agent-id")
    sp.add_argument("--clear", action="store_true")
    sp.add_argument("--program")
    sp.set_defaults(func=cmd_frontdesk)

    sp = sub.add_parser("checkpoint",
                        help="persist a worker's durable progress")
    sp.add_argument("agent", nargs="?", help="agent id (or use --agent-id)")
    sp.add_argument("--agent-id", help="failed or running agent id")
    sp.add_argument("--completed-step", required=True)
    sp.add_argument("--next-step", required=True)
    sp.add_argument("--changed-file", "--changed-files", dest="changed_file",
                    action="append",
                    help="changed path (repeat or comma-separated)")
    sp.add_argument("--test-state", required=True)
    sp.add_argument("--pending-decision", "--pending-decisions",
                    dest="pending_decision", action="append")
    sp.add_argument("--uncertain-operation", "--uncertain-operations",
                    dest="uncertain_operation", action="append")
    sp.add_argument("--generation", type=int)
    sp.add_argument("--program")
    sp.set_defaults(func=cmd_checkpoint)

    sp = sub.add_parser("recover",
                        help="create or adopt one post-failure replacement")
    sp.add_argument("agent", help="failed agent id")
    sp.add_argument("--successor-id",
                    help="known successor id; a different id is refused")
    sp.add_argument("--handle", help="transferable inbox target")
    sp.add_argument("--program")
    sp.set_defaults(func=cmd_recover)

    sp = sub.add_parser("guard",
                        help="PreToolUse hook: note when a tool input is large")
    sp.add_argument("--format", default="hook", choices=("hook",))
    sp.set_defaults(func=cmd_guard)

    sp = sub.add_parser("spawn-guard",
                        help="PreToolUse hook: a spawn or RETUNE must honour "
                             "its entry's recorded rung and mode")
    sp.add_argument("--format", default="hook", choices=("hook",))
    sp.set_defaults(func=cmd_spawn_guard)

    sp = sub.add_parser(
        "statusline",
        help="one line of program status for a harness status bar")
    sp.add_argument("--program")
    sp.add_argument("--to", help="inbox target to report as mine")
    sp.add_argument("--format", default="line",
                    choices=("line", "multiline", "json"))
    sp.add_argument("--color", default="auto",
                    choices=("auto", "always", "never"))
    sp.add_argument("--ascii", action="store_true",
                    help="no glyphs, for a terminal that mangles them")
    sp.add_argument("--track", default="auto", choices=("auto", "off"),
                    help="borrow agent-track's awaiting-a-human count")
    sp.add_argument("--segments",
                    help="comma-separated subset of: %s" % ",".join(STATUS_SEGMENTS))
    sp.add_argument("--stdin", default="auto", choices=("auto", "never"),
                    help="never: do not wait for a harness payload")
    sp.add_argument("--max-lanes", type=int, default=5)
    sp.add_argument("--width", type=int, default=0)
    sp.add_argument("--debug", action="store_true",
                    help="raise instead of rendering nothing")
    sp.set_defaults(func=cmd_statusline)

    sp = sub.add_parser(
        "compaction",
        help="measure this session's context floor and check the window")
    sp.add_argument("action", choices=("measure", "check", "window", "due", "followup", "prompt"),
                    help="measure: floor and recommended window · "
                         "check: SessionStart loop detector · "
                         "window: the number this program should launch with · "
                         "due: the /compact line to send now, or exit 3 · "
                         "followup: the first-turn prompt after that compaction lands · "
                         "prompt: the orchestrator compaction prompt")
    sp.add_argument("--session-id",
                    help="`due`, `followup`: the harness session id, to find its transcript")
    sp.add_argument("--transcript",
                    help="a harness transcript; defaults to this session's")
    sp.add_argument("--program")
    sp.add_argument("--format", default="text",
                    choices=("text", "json", "hook"))
    sp.add_argument("--any-role", action="store_true",
                    help="`window`, `due`, `followup`: answer even for a worker worktree")
    sp.add_argument("--explain", action="store_true",
                    help="`window`, `due`: say on stderr why, for a plugin log")
    sp.set_defaults(func=cmd_compaction)

    sp = sub.add_parser(
        "model", help="check the session's model against the catalogue")
    msub = sp.add_subparsers(dest="model_action", required=True)
    mp = msub.add_parser("check",
                         help="is the resumed session's model current?")
    mp.add_argument("--transcript",
                    help="a harness transcript; defaults to this session's")
    mp.add_argument("--format", default="text", choices=("text", "hook"))
    mp.set_defaults(func=cmd_model_check)

    sp = sub.add_parser(
        "models", help="compare catalogue recommendations with local Claude policy")
    msub = sp.add_subparsers(dest="models_action", required=True)
    mp = msub.add_parser(
        "check", help="list disallowed recommended and unknown allowed Claude IDs")
    common(mp)
    mp.set_defaults(func=cmd_models_check)

    sp = sub.add_parser(
        "rotate",
        help="replace an agent without leaving a dangling one behind")
    rsub = sp.add_subparsers(dest="rotate_action", required=True)

    rp = rsub.add_parser("begin",
                         help="predecessor: record the handoff before spawning")
    rp.add_argument("--handoff", required=True,
                    help="path to the handoff note; must already exist")
    rp.add_argument("--agent-id", required=True,
                    help="YOUR substrate agent id, so the successor can close you")
    rp.add_argument("--handle", help="your inbox target (default: the claimed one)")
    rp.add_argument("--reason")
    rp.add_argument("--force", action="store_true",
                    help="overwrite a rotation record you know is stale")
    rp.add_argument("--to", help=argparse.SUPPRESS)
    rp.add_argument("--program")
    rp.set_defaults(func=cmd_rotate_begin)

    rp = rsub.add_parser("claim",
                         help="successor: take over the predecessor's inbox")
    rp.add_argument("--force-different-worktree", action="store_true",
                    help="accept a split inbox; only after closing the predecessor")
    rp.add_argument("--program")
    rp.set_defaults(func=cmd_rotate_claim)

    rp = rsub.add_parser("complete",
                         help="successor: prove the predecessor is gone")
    rp.add_argument("--alive", help="comma-separated live agent ids")
    rp.add_argument("--assume-none-alive", action="store_true")
    rp.add_argument("--program")
    rp.set_defaults(func=cmd_rotate_complete)

    rp = rsub.add_parser("status", help="what rotation is in flight, if any")
    rp.add_argument("--program")
    rp.set_defaults(func=cmd_rotate_status)

    rp = rsub.add_parser("abort", help="drop the record; closes nothing")
    rp.add_argument("--program")
    rp.set_defaults(func=cmd_rotate_abort)

    sp = sub.add_parser(
        "wake",
        help="track recurring wake-ups so they die with the lanes they insure")
    wsub = sp.add_subparsers(dest="wake_action", required=True)

    wp = wsub.add_parser("register",
                         help="record a heartbeat or schedule you just created")
    wp.add_argument("--id", required=True, help="the substrate's id for it")
    wp.add_argument("--insures", required=True,
                    help="comma-separated open entries, or 'external:<what>'")
    wp.add_argument("--kind", default="heartbeat", choices=WAKE_KINDS,
                    help="heartbeat prompts YOU; schedule spawns a fresh worker")
    wp.add_argument("--owner", help="inbox target it fires into (default: yours)")
    wp.add_argument("--note")
    wp.add_argument("--to", help=argparse.SUPPRESS)
    common(wp)
    wp.set_defaults(func=cmd_wake)

    wp = wsub.add_parser("clear", help="forget a wake you have deleted")
    wp.add_argument("--id", required=True)
    wp.add_argument("--reason")
    wp.add_argument("--to", help=argparse.SUPPRESS)
    wp.add_argument("--program")
    wp.set_defaults(func=cmd_wake)

    wp = wsub.add_parser("list", help="what is set to wake this program")
    wp.add_argument("--json", action="store_true")
    wp.add_argument("--to", help=argparse.SUPPRESS)
    wp.add_argument("--program")
    wp.set_defaults(func=cmd_wake)

    wp = wsub.add_parser(
        "hold", help="suppress idle advisories while waiting on something untracked")
    wp.add_argument("--minutes", type=int, default=60)
    wp.add_argument("--reason")
    wp.add_argument("--clear", action="store_true", help="lift the hold now")
    wp.add_argument("--to", help=argparse.SUPPRESS)
    wp.add_argument("--program")
    wp.set_defaults(func=cmd_wake)

    wp = wsub.add_parser(
        "check", help="turn-end hook: the across-ticks view of a wake loop")
    wp.add_argument("--format", default="text", choices=("text", "hook"))
    wp.add_argument("--to", help=argparse.SUPPRESS)
    wp.add_argument("--program")
    wp.set_defaults(func=cmd_wake)

    sp = sub.add_parser(
        "escalate", help="raise a lane's model rung, on a recorded signal")
    sp.add_argument("entry", nargs="?", help="entry id or agent id")
    sp.add_argument("--to", help="the rung to raise to, one of %s"
                                 % ", ".join(MODEL_RUNGS))
    sp.add_argument("--effort", help="the effort to raise to, one of %s"
                                     % ", ".join(EFFORT_LEVELS))
    sp.add_argument("--long-context", action="store_true",
                    help="allow the long-context variant of the lane's model")
    sp.add_argument("--reason", help="the observed signal; required, and kept")
    sp.add_argument("--evidence",
                    help="where the signal is: field:<brief field>, entry:<id>, "
                         "or a path; required")
    sp.add_argument("--scope", choices=ESCALATION_SCOPES,
                    help="task: carries to a fresh lane from this brief; "
                         "attempt: answers one weak pass and does not; required")
    sp.add_argument("--log", action="store_true",
                    help="read the record back, grouped by archetype")
    sp.add_argument("--json", action="store_true")
    common(sp)
    sp.set_defaults(func=cmd_escalate)

    sp = sub.add_parser("budget", help="show or set this program's spend limit")
    sp.add_argument("--set", dest="limit", type=float,
                    help="USD; omit to show the current limit")
    sp.add_argument("--program")
    sp.set_defaults(func=cmd_budget)

    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except OrchError as exc:
        print("orch: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
