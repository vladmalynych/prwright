# prwright

**Turn owner approvals into tested, reviewed pull requests.**

[![Release](https://img.shields.io/github/v/release/vladmalynych/prwright)](https://github.com/vladmalynych/prwright/releases)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![Typed](https://img.shields.io/badge/typing-mypy%20strict-informational)

prwright is a config-driven Python engine that runs coding agents from GitHub Actions. You file
an issue and approve it. prwright writes an implementation brief and splits the work into
ordered slices. For each slice it develops, tests and reviews a change and opens a pull request
whose CI has already run. When the last slice merges, it checks the parent's acceptance
criteria and closes the parent.

You make two kinds of decision. You approve each piece of work once, and you merge each slice
PR or comment `/ai-fix`. Everything between those decisions is automatic. For a feature split
into N slices, that is **N + 2 owner actions instead of 3N + 1**.

The agents never hold a GitHub write credential. Every write goes through one deterministic
component, the Applier, which re-checks everything the agents produced before it acts.

## Contents

- [How it works](#how-it-works)
- [Commands](#commands)
- [Security model](#security-model)
- [State and labels](#state-and-labels)
- [Requirements](#requirements)
- [Installation](#installation)
- [Setup](#setup)
- [Configuration](#configuration)
- [CLI reference](#cli-reference)
- [Operations](#operations)
- [Development](#development)
- [Specification](#specification)
- [License](#license)

## How it works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/owner-flow-dark.svg">
  <img alt="Swimlane: the owner files and approves an issue; prwright briefs, splits and advances through slices with an agent build loop; the owner merges or requests a fix for each slice PR; an acceptance check closes the parent." src="docs/images/owner-flow.svg" width="960">
</picture>

| Stage | What happens |
|---|---|
| **Brief** | When the owner opens an issue, the enhancer agent writes an implementation brief: goal, acceptance criteria, where to change, steps and tests. It ends with a status: `plan:ready`, `plan:split`, `plan:needs-info` or `plan:blocked`. |
| **Split** | A `plan:split` brief becomes 2–3 `[k/N]` sub-issues, linked as native sub-issues and chained with `blocked_by` dependencies. |
| **Advance** | After approval, the reconciler picks the first open slice with no open blockers. It briefs the slice against the latest merged code, then dispatches the build. |
| **Build loop** | The developer agent edits the code, the configured checks run outside the agent, and the reviewer agent returns a verdict. Rounds repeat up to `loop.max_fixes`. |
| **Publish** | The Applier pushes `agent/issue-<n>` and opens a **ready** PR if every check passed and the reviewer approved, or a **draft** labelled `agent:needs-human` if not. The PR is opened with the App token, so CI runs without a manual approval. |
| **CI** *(optional)* | With `ci.auto_merge: true`, an approved ready PR is merged once CI passes on its exact head. A red run is re-run, then fixed with the CI log, then handed back to the owner as a draft. |
| **Validate** | When every slice is closed as completed, the checks run on the default branch and the acceptance agent judges the parent's criteria. On accept, the parent closes. On reject, prwright creates a `[fix]` slice (at most two rounds). |
| **Halt** | Missing information, a blocked slice, a draft PR, a dependency change or an exhausted validation stops the cascade. The parent is labelled `ai:needs-human` with the reason, and `/ai-implement` resumes it. |

Inside one work job, the build loop runs rounds until the reviewer approves or the fix budget
runs out:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/build-loop-dark.svg">
  <img alt="Flowchart: the developer agent, then the checks, then the reviewer agent; failed checks or requested changes start a fix round while max_fixes and the time budget last; the loop ends approved with a ready PR, needing a human with a draft PR, or in error when the agent fails." src="docs/images/build-loop.svg" width="960">
</picture>

## Commands

Only the repository owner can issue commands. A command must be on the first line of a new
comment.

| Command | Where | Effect |
|---|---|---|
| `/ai-implement` | Issue | Approves the issue and starts the cascade. On a halted issue, resumes it. On a slice, acts on its parent. |
| `/ai-fix [request]` | Agent PR | Runs another build round on the PR with your request as feedback. |
| `/ai-replan [note]` | Issue | Writes a new brief, taking the note into account. A parent that already has slices is never re-split. |
| *(plain comment)* | Issue labelled `plan:needs-info` | Your answer re-runs the brief. |

Add the `ai:stop` label to an issue to take it out of the cascade. Set `cascade.auto_approve:
true` to approve new top-level issues you open without commenting `/ai-implement`.

## Security model

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/architecture-dark.svg">
  <img alt="Architecture: the work job runs the OpenCode agent with a read-only token and LiteLLM as its only egress; it hands an untrusted artifact to the apply job, where the Applier is the only component that writes to GitHub." src="docs/images/architecture.svg" width="960">
</picture>

Security is built into the architecture rather than the prompts. No job combines untrusted
input, a write credential and an outbound channel.

- **Separate jobs for agents and writes.** The *work* job runs agents with a read-only
  `GITHUB_TOKEN` and a budget-capped LiteLLM key. The *apply* job mints the GitHub App token
  and runs no agent. They hand off through an Actions artifact.
- **The Applier is the only writer.** It treats the artifact as untrusted. It re-parses every
  agent output contract, re-runs the patch gates and secret scan, and enforces a cap on each
  kind of write. Unknown kinds are rejected.
- **Bounded write surface.** The App has no `workflows`, administration or secrets
  permission. It pushes only `agent/issue-*` branches. It never approves a PR, and it merges
  only through the opt-in `ci.auto_merge` path.
- **Protected paths.** One list (`.github/`, agent configuration, build files, and
  `pyproject.toml` outside its dependency lists) is enforced on the agent and again at
  publish. A patch that touches a protected path is rejected whole.
- **Clean inputs and outputs.** Issue and comment text is sanitized before it reaches a prompt
  (hidden HTML, invisible Unicode, size caps). Agent text is neutralized before it reaches
  GitHub, so it cannot carry mentions or commands.
- **Trusted controls.** Before each agent call, the agent configuration is restored from the
  default branch and symlinks are rejected.
- **Owner-only triggers.** Commands and new issues act only when they come from the repository
  owner.

> [!IMPORTANT]
> On a private repository under GitHub Free, rulesets and branch protection are unavailable,
> so nothing on the platform enforces a human merge. That guarantee then lives in prwright's
> code. Keep `ci.auto_merge: false` unless you want green agent PRs merged automatically,
> and add a ruleset on the default branch where your plan allows one.

## State and labels

GitHub is the only state store. Each issue has one status comment from the bot. A hidden JSON
block in that comment holds the authoritative state: approval, phase, slices, rounds and halt
reason. Labels are a projection of that state and are rewritten on every step, so a hand-edited
label is overwritten.

| Label | Meaning |
|---|---|
| `plan:ready` · `plan:split` · `plan:needs-info` · `plan:blocked` | Status of the latest brief |
| `ai:approved` · `ai:validating` · `ai:needs-human` | Cascade state of an issue or parent |
| `agent:running` · `agent:pr` | A build is running, or a PR exists |
| `agent:ready-for-human` · `agent:needs-human` · `agent:deps-change` | Outcome of the last build on a PR |
| `ai:stop` | **Owner input.** Halts the cascade; never changed by the bot |

## Requirements

- Python 3.11 or later.
- A self-hosted GitHub Actions runner with the [OpenCode](https://opencode.ai) CLI and
  prwright installed. The example workflows use `runs-on: planner-ai`; change it to your
  runner's label.
- OpenCode agents named `issue-enhancer`, `developer`, `reviewer` and `acceptance` in the
  repository's `.opencode/` directory.
- An OpenAI-compatible model endpoint, such as a [LiteLLM](https://docs.litellm.ai) proxy.
- A private GitHub App installed on the repository with these permissions:

  | Permission | Access |
  |---|---|
  | Issues, Pull requests, Contents | Read and write |
  | Metadata | Read |
  | Checks | Read and write *(optional)* |
  | Workflows, Administration, Secrets | **None** |

## Installation

Each [release](https://github.com/vladmalynych/prwright/releases) publishes a wheel and an
sdist. Install it into the runner image:

```bash
pip install https://github.com/vladmalynych/prwright/releases/download/v0.1.6/prwright-0.1.6-py3-none-any.whl
```

Or install from source:

```bash
pip install "git+https://github.com/vladmalynych/prwright@v0.1.6"
```

## Setup

1. **Create the GitHub App** with the permissions above. Disable its webhook and install it on
   the repository.
2. **Add the repository settings** that the workflows read:

   | Name | Kind | Value |
   |---|---|---|
   | `AIB_APP_CLIENT_ID` | Variable | The App's client ID |
   | `AIB_APP_PRIVATE_KEY` | Secret | The App's private key |
   | `LITELLM_API_KEY` | Secret | A budget-capped key for the model endpoint |
   | `PRWRIGHT_ENABLED` | Variable | `true` (the global kill switch) |

3. **Copy the examples** into your repository: [`examples/.github/prwright.yml`](examples/.github/prwright.yml)
   and the seven workflows in [`examples/.github/workflows/`](examples/.github/workflows).
   Set `repository.owner`, `repository.default_branch` and `identity.app_slug`, and replace
   `master` and `planner-ai` in the workflows if yours differ.
4. **Create the labels** once by running `prwright setup` with the App token, for example from
   a manual run of `agent-events.yml`.
5. **File an issue** as the owner. prwright posts a brief; comment `/ai-implement` to start.

| Workflow | Trigger | Runs |
|---|---|---|
| `agent-events.yml` | Issue opened, reopened or closed; hourly schedule | `event`, `reconcile` |
| `agent-command.yml` | Owner comment | `command` |
| `agent-brief.yml` | Dispatch | `brief run` → `brief apply` |
| `agent-advance.yml` | Dispatch | `advance` |
| `agent-implement.yml` | Dispatch | `implement run` → `implement apply` |
| `agent-validate.yml` | Dispatch | `validate run` → `validate apply` |
| `agent-ci.yml` | CI workflow completed on an agent PR | `ci` |

Each workflow is a thin trigger: guards, permissions, token minting and one `prwright` call.
All orchestration logic lives in the package.

## Configuration

prwright reads `.github/prwright.yml`. The schema is strict: unknown keys are rejected, and
every section you omit takes its defaults. A minimal configuration:

```yaml
schema_version: 1

repository:
  default_branch: master
  owner: your-github-login        # the only identity allowed to trigger prwright

identity:
  app_slug: your-app-slug         # bot login is "<app_slug>[bot]"

setup:
  - {run: [python, -m, pip, install, -e, ".[dev]"], timeout: 10m}

checks:
  commands:
    - {name: pre-commit, run: [pre-commit, run, --all-files], timeout: 15m, rerun_if_tree_changed: true}
    - {name: pytest, run: [python, -m, pytest], timeout: 15m}

loop:
  max_fixes: 10
```

| Section | Controls |
|---|---|
| `repository`, `identity` | Owner, default branch and bot identity |
| `engine`, `llm`, `agents`, `prompts` | Agent runtime, model endpoint, agent names, models, timeouts and prompts |
| `setup`, `checks` | Commands run before the agents, and the checks every round must pass |
| `loop` | Build rounds, work budget and handling of incomplete runs |
| `split`, `cascade` | Slice count and size, auto-approval, validation rounds and reviewer follow-ups |
| `ci` | Auto-merge, merge method, re-runs and CI-driven fix rounds |
| `publish`, `protected_paths`, `deps` | Branch prefix, draft rule, patch limits and paths agents may not touch |
| `sanitizer`, `output`, `secrets`, `security` | Input and output cleaning, secret scanning and the kill-switch variable |

Run `prwright schema` to print the full JSON Schema with every default, and
`prwright validate-config` to check a file.

## CLI reference

```text
prwright [--config PATH] [--dry-run] [--log-format json|console] <command>
```

| Command | Purpose |
|---|---|
| `command --event FILE` | Parse, authorize and act on an owner comment |
| `event --event FILE` | Handle an issue being opened, reopened or closed |
| `ci --event FILE` | Merge a green agent PR, or re-run or fix a red one |
| `brief run` / `brief apply` | Write an implementation brief / publish it and create slices |
| `advance --target N` | Run the reconciler for a parent or single issue |
| `implement run` / `implement apply` | Run the build loop / publish the branch and PR |
| `validate run` / `validate apply` | Run the acceptance check / close the parent or create a fix slice |
| `reconcile --all \| --issue N` | Scheduled sweep that repairs labels and restarts stalled work |
| `plan --issue N` | Print the reconciler's next step without acting |
| `setup` | Create any missing bot labels |
| `validate-config` | Validate the configuration file |
| `schema` | Print the configuration's JSON Schema |

`--dry-run` renders every proposed write into the job summary and changes nothing.

| Exit code | Meaning |
|---|---|
| `0` | Success, or nothing to do |
| `2` | Configuration error |
| `3` | Agent output broke its contract and could not be repaired |
| `4` | Gate rejection: protected path, secret or cap |
| `5` | GitHub API, state or publish error |
| `6` | Infrastructure error: model endpoint, agent crash or runner |

## Operations

**Stopping work**

| Scope | How | Effect |
|---|---|---|
| Everything | Set `PRWRIGHT_ENABLED` to anything but `true` | No new job starts |
| One issue or parent | Add the `ai:stop` label | The cascade halts; remove the label and comment `/ai-implement` to resume |
| A running job | Cancel the workflow run | The apply job still records the work job's last checkpoint |
| Emergency | Suspend the App installation and revoke the model key | All writes and model calls stop |

**Resuming.** The status comment on a halted issue names the reason. Fix the cause, answer the
question or update the PR, then comment `/ai-implement`. A halt caused by a draft PR clears by
itself once that PR becomes ready or merges.

**Reading a run's log.** Each agent call logs a `start` line, then one line per tool call,
then an `end` line with its status, duration, steps and tool calls. Every line is tagged with
the call's title and model, for example `[review #12 round 2 · chatgpt-6.2-sol] edit
tests/test_api.py`, so the developer, reviewer and repair calls of each round can be told
apart.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/agent-call-dark.svg">
  <img alt="Sequence: a prwright step sends an agent request to the OpenCode engine, which restores trusted config and starts opencode run; for each model step OpenCode calls LiteLLM and emits an NDJSON event that the engine logs live; on exit the engine returns an agent result, and the step may send one repair prompt in the same session." src="docs/images/agent-call.svg" width="960">
</picture>

**Rules of thumb.** Do not edit `plan:*`, `ai:*` or `agent:*` labels by hand, apart from
`ai:stop`. Do not push to `agent/issue-<n>` while a run for that issue is queued.

## Development

```bash
python -m pip install -e ".[dev]"
pre-commit install

python -m pytest                 # tests
ruff check src tests             # lint
ruff format src tests            # format
mypy                             # strict type check
```

| Path | Contents |
|---|---|
| [`src/prwright/reconciler.py`](src/prwright/reconciler.py) | Pure planning function: GitHub snapshot in, next step out |
| [`src/prwright/steps/`](src/prwright/steps) | One module per CLI step |
| [`src/prwright/apply.py`](src/prwright/apply.py) | The Applier, the only code that writes to GitHub |
| [`src/prwright/contracts/`](src/prwright/contracts) | Strict parsers for brief, split, verdict and acceptance outputs |
| [`src/prwright/engines/`](src/prwright/engines) | The `AgentEngine` protocol, the OpenCode engine and a scripted fake |
| [`src/prwright/github/`](src/prwright/github) | The GitHub port, its REST adapter and an in-memory fake |
| [`src/prwright/gates.py`](src/prwright/gates.py), [`sanitize.py`](src/prwright/sanitize.py), [`neutralize.py`](src/prwright/neutralize.py), [`secrets.py`](src/prwright/secrets.py) | Patch gates, input sanitizer, output neutralizer and secret scanner |
| [`tests/`](tests) | Unit and step tests against the fake engine and fake GitHub |
| [`examples/`](examples) | Configuration and workflows to copy into a repository |

Swapping OpenCode for another CLI agent means adding one module under `engines/` that
implements `AgentEngine`.

**Releases.** Every merge to `master` that changes the package publishes the next patch
version through [`release.yml`](.github/workflows/release.yml), with the wheel and sdist
attached. Run the workflow by hand to release a minor or major version.

## Specification

[`docs/SPEC.md`](docs/SPEC.md) is the full design specification, and the code cites it by
section number (for example, `SPEC 3.6`). Useful entry points:

| Section | Topic |
|---|---|
| [2](docs/SPEC.md#2-owner-flow-two-kinds-of-manual-step-everything-else-automatic) | Owner flow |
| [3](docs/SPEC.md#3-architecture-and-components-thin-triggers-a-pure-reconciler-a-single-writer) | Architecture, interfaces and the Proposal/Applier write gate |
| [4](docs/SPEC.md#4-state-model-hidden-json-is-the-truth-labels-are-a-projection) | State model and state machines |
| [5](docs/SPEC.md#5-formats-and-contracts-every-string-a-parser-touches) | Agent output contracts and the full configuration reference |
| [6](docs/SPEC.md#6-step-algorithms-what-each-job-does-in-order) | Step algorithms |
| [8](docs/SPEC.md#8-security-model-and-restrictions) | Threat model and security controls |
| [9](docs/SPEC.md#9-limits-and-timeouts) | Limits and timeouts |

The diagram sources are in [`docs/diagrams/`](docs/diagrams), and the README embeds their
SVG exports from [`docs/images/`](docs/images).

## License

MIT, as declared in [`pyproject.toml`](pyproject.toml).
