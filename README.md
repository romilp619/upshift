# Upshift

**An autonomous migration agent that finishes what the official codemod can't.**

Point it at a Python repo stuck on Pydantic v1. It runs `bump-pydantic`, then
lets the interpreter tell it what is still broken, fixes the file that explains
the most failures, proves every edit against the whole package and a regression
suite, and rolls back anything that doesn't move the number.

Built for [neatHack 2026](https://neatlogs.com/hackathon) with **neatlogs**,
**Entire** and **cfo.ai**.

---

## The result

Target: [`steamship-core/python-client`](https://github.com/steamship-core/python-client) —
199 modules, pinned to `pydantic~=1.10.2`.

| | Modules importable | Green tests |
|---|---|---|
| Pydantic v1 — the original code | 198 / 199 | 62 / 62 |
| v2, untouched | 31 / 199 | 0 / 62 |
| v2 + `bump-pydantic` (official codemod) | **31 / 199** | 0 / 62 |
| v2 + `bump-pydantic` + **Upshift** | **199 / 199** | **62 / 62** |

That row is one complete run. It is not every run: **6 of 14 finished runs completed the migration (43%)**. A run is
complete only when every module imports *and* no regression test fails — a run
that finishes with a test still failing is incomplete, and is reported that way.

The rate is not stable yet. Every run before two harness fixes (the test phase
ignoring the agent's own redirects, and a failure that could not be traced to
any file) stopped short of 62/62: **0 of 8**. Every run after them completed:
**6 of 6**, including all three arms of the ablation below, run on commit
`d041a87` and recorded as such. Six runs on one repository is still a small
sample, but every run on the current harness has completed.

The codemod exits cleanly, changes 11 files, and **gains zero modules**. It does
mechanical renames; it cannot decide that `fetch_if_exists = False` on a model
must become `fetch_if_exists: ClassVar[bool] = False` — that takes reading how
the attribute is used. That gap is the product.

How the metric works, and the baseline measurements:
[`bench/baseline-python-client.md`](bench/baseline-python-client.md).

## Verify it yourself

Every command below was run from a fresh clone (Linux/WSL, Python 3.10). Steps
1 to 3 need **no accounts and no API keys**.

**1. Install** (about a minute)

```bash
git clone https://github.com/romilp619/upshift && cd upshift
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

**2. Check the code and the recorded evidence** (seconds)

```bash
python -m pytest tests -q        # 52 passed
python -m upshift report         # every recorded run; 6 of 14 complete; the codemod alone at 31/199
python scripts/incident.py       # the incident found in neatlogs: 7 redirects -> 1, 56/62 -> 62/62 tests
```

**3. Measure the migration yourself** (about a minute; no model is called)

```bash
bash scripts/setup_target.sh     # clones the target repo and builds its venv on Pydantic v2
python scripts/verify_result.py  # imports all 199 modules and runs the 62 tests, before and after
```

Expected output:

```
start   modules importable: 31/199    regression tests: 0/62 passing
result  modules importable: 199/199   regression tests: 62/62 passing
modules 31/199 -> 199/199, tests 0 -> 62: VERIFIED
```

`setup_target.sh` shows a pip warning that steamship requires `pydantic~=1.10.2`.
That is expected: it is the break Upshift repairs. The migrated code is the
branch [`upshift/verified`](https://github.com/romilp619/python-client/tree/upshift/verified)
on the target's fork; its commits show every file the agent changed and why.

**4. Run the agent yourself** (about 7 minutes; needs a model key)

```bash
cp .env.example .env             # set ANTHROPIC_API_KEY or XAI_API_KEY; NEATLOGS_API_KEY is optional
python -m upshift run --target python-client --config no-entire --workdir /tmp/upshift-run
```

It prints one line per file and ends with `COMPLETE`, or `INCOMPLETE` plus the
exact modules and tests still failing. It works in its own git worktree, so the
target clone is left as it was. For Token Harbor or another Anthropic-compatible
gateway, set `UPSHIFT_BASE_URL` and `UPSHIFT_MODEL` in `.env` (the headline runs
used `claude-haiku-5.5:free`). For Grok, set `XAI_API_KEY`; with that key alone
the model defaults to `grok-4.7`. Details are in
[Running with Grok](#running-with-grok).

**5. The sponsor tools**

- **neatlogs:** with `NEATLOGS_API_KEY` set, each run appears as a trace (workflow
  `upshift`) at app.neatlogs.com, with one span per file, import probe and test run.
- **Entire:** [Trail #1](https://entire.io/gh/romilp619/python-client/trails/1)
  holds the review finding and its fix. The `graph` and `graph+memory` configs use
  the Entire CLI: `ENTIRE_TOKEN_STORE=file entire login`, then
  `python -m upshift setup --target python-client` to index Graph.
- **cfo.ai:** the analysis is in [BUSINESS.md](BUSINESS.md). cfo.ai reads the
  agent's run data from a live MCP server on AWS,
  `https://44-198-170-139.sslip.io/mcp` (EC2 behind Caddy; see
  [DEPLOY.md](DEPLOY.md)). It requires a private key, so a request without one
  gets `401`. To query the same server yourself, run it locally:

  ```bash
  python -m upshift.mcp_server --host 127.0.0.1 --port 8787 --api-key test &
  curl -s -X POST http://127.0.0.1:8787/mcp -H "X-API-Key: test" \
    -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
    -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"migration_results","arguments":{}}}'
  ```

## How it works

```mermaid
flowchart TD
    start(["Repo written for Pydantic v1,<br/>installed with Pydantic v2"]) --> codemod["Run bump-pydantic<br/>the mechanical renames"]
    codemod --> imports{"Phase 1<br/>Does every module import?"}
    imports -- "no" --> pickI["Pick the next file<br/>a redirect first, else the file<br/>behind the most import failures"]
    imports -- "yes" --> tests{"Phase 2<br/>Does every selected<br/>regression test pass?"}
    tests -- "no" --> pickT["Pick the next file<br/>a redirect first, else the file<br/>behind the most failing tests"]
    tests -- "yes" --> pins["Pin pydantic to 2.x<br/>in requirements"]

    pickI --> ask
    pickT --> ask

    subgraph repair ["Repair and verify one file · up to 3 attempts"]
        ask["Ask the model, showing the file<br/>and the real traceback"] --> answer{"What does<br/>it return?"}
        answer -- "NO_CHANGE_NEEDED:<br/>the cause is in another file" --> redirect["Queue that file<br/>as the next pick"]
        answer -- "a patch" --> guard{"Guard: no test skipped,<br/>deleted or weakened?"}
        guard -- "no" --> retry["Roll back<br/>retry with the reason"]
        guard -- "yes" --> verify["Apply it, re-import every module,<br/>run the regression tests"]
        verify --> gate{"Nothing fell, and<br/>something improved?"}
        gate -- "no" --> retry
        retry -- "attempts left" --> ask
        retry -- "3 attempts used" --> skip["Skip the file"]
        gate -- "yes" --> keep["Keep it<br/>commit with before and after numbers"]
    end

    redirect --> next(("next"))
    keep --> next
    skip --> next
    next -. "in phase 1" .-> imports
    next -. "in phase 2" .-> tests

    pins --> final{"Every module imports and<br/>no selected test fails?"}
    final -- "yes" --> complete(["COMPLETE"])
    final -- "no" --> incomplete(["INCOMPLETE<br/>lists exactly what still fails"])
```

Each phase ends when its check passes, or when no file is left that can still
move a number; the run then says COMPLETE or INCOMPLETE and lists what still fails.

1. **The interpreter drives the work.** Every module is imported in a fresh
   process; each failure is blamed on the deepest in-repo frame of its
   traceback, and the file that explains the most failures goes first. A regex
   over the source can't tell which file is breaking the build — a traceback can.
2. **The agent sees the error.** The failing traceback is in the first prompt.
   Without it, the model looked at a plausible file and returned it unchanged.
3. **Every edit is proven.** A patch is kept only if importable modules rise or
   failures blamed on that file fall — and never if importable modules or
   passing tests drop. Otherwise it is rolled back and the agent retries with the
   new error, up to three times.
4. **It can say "not here".** If the cause lives in another file — a base class,
   a shared model — the agent answers `NO_CHANGE_NEEDED: <path>` and the loop
   follows it.
5. **It remembers** — though on this target that did not help. Each accepted
   file yields one repo-specific lesson, carried into later prompts and written
   into the commit as an `Upshift-Lesson:` trailer for Entire search to find on
   a later run. The ablation below shows it made results *worse* here; the
   mechanism works, the premise did not hold.

## The three sponsor tools — and what each one actually does here

| | Role | Evidence |
|---|---|---|
| **neatlogs** | Every LLM call, import check, test run, Graph query and search is a span. Token counts and cost per file come from these traces. | one trace per arm, tagged `no-entire` / `graph` / `graph+memory` |
| **Entire Graph** | Before each edit: the definitions, base classes and callers of the models in the file, plus the narrowest covering test. | 583 files, 2,118 symbols, 14,138 relations indexed. **Measured: no change to outcome or path on this benchmark** — 27% more input, see the ablation |
| **Entire search** | Recall for the memory arm: related commits from the repo's history and from earlier Upshift runs. | finds e.g. a 2023 commit *"Fix pydantic validators"*. **Measured with memory: no change to outcome or path** — 87% more input |
| **Entire Trails** | The migration branch is a Trail; six runners (review, risk, security, drift, confidence, summary) are committed to the fork's default branch and evaluate each push. | [trail #1](https://entire.io/gh/romilp619/python-client/trails/1) — **the review runner found a high-severity bug the agent's own checks could not see** (a stale dependency pin); the agent now fixes it itself |
| **cfo.ai** | Ari is connected to the agent's telemetry over MCP and builds pricing and revenue from measured cost — and caught a 2× error in our own cost reporting. | [`BUSINESS.md`](BUSINESS.md) |

What each tool verifiably did on this benchmark:

- **neatlogs** recorded every step, and its token counts are the source of
  every cost figure here.
- **Entire Trails** reviewed the finished branch and caught a real bug the
  agent's own checks were blind to. That changed the agent: dependency pins
  are now part of every run.
- **Entire Graph and search** were wired in and measured. On this benchmark
  they changed nothing the agent did — the same files, in the same order, with
  the same outcomes — and cost extra input. They are reported as overhead, not
  as an improvement.
- **cfo.ai** read the run costs live over MCP, built the pricing, and caught a
  2× error in our own cost reporting.

## Ablation: does each tool earn its place?

One pass, three arms, run back to back on the **same commit (`d041a87`), same
model (`claude-haiku-5.5:free`), same starting repository (`3bcc5d7`, 31/199
modules) and same 62-test suite.** Only the context given to the agent changes.
Each arm's run record states the commit it ran on, and the driver refused to
start on uncommitted code. Pass record:
[`evidence/ablations/20261011-2212-d041a87/`](evidence/ablations/20261011-2212-d041a87/).

| Config | Outcome | Modules importable | Green tests | Files migrated | LLM calls/file | Actual cost/file | Rollbacks |
|---|---|---|---|---|---|---|---|
| v2, untouched | - | 31 / 199 | 0 | - | - | - | - |
| `bump-pydantic` (codemod alone) | incomplete | **31 / 199** | 0 | 11 changed | - | $0 | - |
| no-entire | **complete** | **199 / 199** | 62 | 22/23 | 1.0 | $0.0000 | 0 |
| graph | **complete** | **199 / 199** | 62 | 22/23 | 1.0 | $0.0000 | 0 |
| graph+memory | **complete** | **199 / 199** | 62 | 22/23 | 2.0 | $0.0000 | 0 |

Outcome across these runs: **3 of 3 complete** (100%). A run is complete only when every module imports and no regression test fails; finishing is not the same as migrating.

| | no-entire | graph | graph+memory |
|---|---|---|---|
| Files worked on / fixed first try | 23 / 23 | 23 / 23 | 23 / 23 |
| LLM calls per file | 1 | 1 | 2 (adds a lesson-extraction call) |
| Retries (rollbacks) | 0 | 0 | 0 |
| Redirects followed | 1 | 1 | 1 |
| Input tokens | 110,133 | 139,481 | 205,779 |
| Output tokens | 66,699 | 64,988 | 64,578 |
| Input tokens per step | 4,788 | 6,064 (+27%) | 8,947 (+87%) |
| Duration | 7.5 min | 8.2 min | 10.1 min |
| Cost at Haiku 5.5 list | $0.044 | $0.046 | $0.053 |
| Cost at Sonnet 5.5 list | $0.89 | $0.93 | $1.06 |
| Cost at Opus 5.5 list | $1.78 | $1.86 | $2.12 |

Actual cost of every arm: $0.00 (free tier). The list-price figures are the
measured tokens priced, not invoices.

**All three completed, and all three took the identical path** — the same 23
files in the same order with the same outcomes, every one fixed on the first
attempt. Entire Graph context and carried-forward lessons changed no decision
the agent made. They added input: 27% more with Graph, 87% more with Graph and
memory (263 items recalled, 22 written — the 87% includes one extra call per
accepted file to extract its lesson), and up to 2.6 more minutes per run.

So on this target, with this model and this harness, **the extra context is
overhead**. The traceback and the file are enough for the agent to choose
correctly, and there was nothing left for more context to improve: the
baseline arm already made no mistakes.

### What this replaces

An earlier pass — same model, older harness — reported that memory made results
*worse* (55/62 against 61/62), and a DeepSeek pass reported that Graph cut
rollbacks from 15 to 9. **Neither reproduces here.** Both came from harness
versions with bugs since fixed (ignored redirects, an unattributable failure,
and a fence extractor that mangled correct answers), and those bugs produced
the very rollbacks and shortfalls the differences were measured in. They are
kept under `evidence/ablations/` and `evidence/runs/pre-extractor-fix/` as
history, not as findings.

This is one run per arm. It shows the context did not change behaviour on this
repository; it does not show it never would. A larger codebase, a less
mechanical migration, or a weaker model could give the context something to
do — none of those were tested.

Reproduce:

```bash
python -m upshift run --target python-client --config no-entire
python -m upshift run --target python-client --config graph
python -m upshift run --target python-client --config graph+memory
python -m upshift report
```

### Grok 4.7 via Azure AI Foundry (one arm)

The table above is `claude-haiku-5.5:free`, three arms. The Grok run is a
single `no-entire` arm on the same target and the same pin (`3bcc5d7`), model
`grok-4.7` through Azure AI Foundry (deployment `grok-4-7`). `graph` and
`graph+memory` were not started. The arm was stopped at the time limit and
the run record is `cancelled`. It is not a finished migration.

Run `no-entire-1208-1106-a709`, harness `2fa6393`, pass
[`evidence/ablations/20261208-1106-2fa6393/`](evidence/ablations/20261208-1106-2fa6393/).
Recorded summary: **137 / 199** modules importable (from 31 / 199 after the
codemod), **12 / 62** regression tests passing, 3 files migrated, 4
quarantines, 12 rollbacks, 8,853.8 s, `total_cost_usd` **0.028**. That cost
is the measured tokens at the xAI list rate in `upshift/llm.py`. The Azure
response did not include a dollar amount.

| | Haiku `no-entire` | Grok 4.7 `no-entire` (Azure AI Foundry) |
|---|---|---|
| Status | complete | cancelled (stopped at the time limit) |
| Modules importable | 199 / 199 | 137 / 199 |
| Green tests | 62 / 62 | 12 / 62 |
| Files migrated | 22/23 | 3 |
| Rollbacks | 0 | 12 |
| Duration | 7.5 min | 8,853.8 s |
| Input / output tokens | 110,133 / 66,699 | 10,373 / 2,601 |

Token totals are the sum of the file records. The three migrated files:

| File | Modules after | Tests | Input | Output | Seconds |
|---|---|---|---|---|---|
| `src/steamship/data/package/package.py` | 116 / 199 | 10 | 2,022 | 683 | 92.71 |
| `src/steamship/agents/schema/action.py` | 135 / 199 | 12 | 1,575 | 235 | 23.54 |
| `src/steamship/agents/functional/functions_based.py` | 137 / 199 | 12 | 2,979 | 1,628 | 68.93 |

`src/steamship/agents/llms/steamship_llm.py` redirected to
`src/steamship/plugin/capabilities.py` (2,215 in, 16 out, 102.26 s). That
follow-up call had not finished when the arm was stopped, and the unverified
edit was discarded.

`src/steamship/base/model.py` was quarantined four times. Three of those picks
recorded **0 tokens** (the calls timed out before a reply). The fourth
recorded 1,582 in / 39 out and was still quarantined.

| Pick | Seconds | Attempts | Rollbacks | Input | Output |
|---|---|---|---|---|---|
| 1 | 2,852.78 | 3 | 3 | 0 | 0 |
| 2 | 2,489.56 | 3 | 3 | 0 | 0 |
| 3 | 503.85 | 3 | 3 | 0 | 0 |
| 4 | 1,340.84 | 3 | 3 | 1,582 | 39 |

## Failure and recovery

Every rollback is recorded per file in `evidence/runs/*.jsonl` (`attempts`,
`rollbacks`), and a worked case is in
[`evidence/RECOVERY.md`](evidence/RECOVERY.md).

On `deepseek-v4.1-flash`, `src/steamship/base/model.py` took **three attempts
with two rollbacks**: two patches were written, verified against all 199
modules and the regression suite, rejected and reverted; the third was kept and
took the package from 135 to **165 importable modules**. The rejected patches
never reached a commit.

The same run quarantined `src/steamship/plugin/capabilities.py` after twelve
rollbacks rather than shipping a change it could not justify — and still
finished at 199/199 modules and 59/62 tests.

On Haiku the no-Entire arm needed **no** rollbacks at all, so the recovery
evidence comes from the DeepSeek run.

## What broke along the way

The agent didn't work until it was measured honestly. Each of these would have
put a false number in front of you, and each was found by running it:

| Bug | Effect | Fix |
|---|---|---|
| A pytest collection crash parses as 0 failed / 0 errors | every file recorded as migrated against an empty diff | gate on the import probe, not on pytest alone |
| The import probe used `pkgutil.walk_packages` | one broken subpackage reported the whole package as 0/198 | import each module from disk independently |
| `entire graph search` called with a positional query | errored, returned `""` — Graph context never reached the agent | `--query`, `--format agent` |
| `.entire/` committed on the work branch | `reset --hard` deleted it; Entire went "not set up" mid-run | pin includes `.entire/`; restored on reset |
| Files worked alphabetically | correct edits rolled back for not being the current blocker | follow the traceback |
| The prompt never contained the error | the blocking file came back "no change" four times | traceback in the first attempt |
| Mean cost per file over 4 files, one 10k-token outlier | cost overstated ~2× — **caught by cfo.ai's Ari** | report the median |

## Quick start

```bash
git clone https://github.com/romilp619/upshift && cd upshift
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env        # a model key; NEATLOGS_API_KEY optional
bash scripts/setup_target.sh   # the target repo and its Pydantic v2 venv
ENTIRE_TOKEN_STORE=file entire login

python -m upshift setup    --target python-client
python -m upshift baseline --target python-client
python -m upshift run      --target python-client --config graph+memory
python -m upshift report
```

Any Anthropic-compatible endpoint works via `UPSHIFT_BASE_URL`. The headline
runs here used `claude-haiku-5.5:free` through Token Harbor: the final ablation
(`evidence/ablation.json`) and the recorded demo run of 12 Oct. An earlier,
independent pass used `deepseek-v4.1-flash`, also on the free tier
(`evidence/runs/deepseek/`). Claude-only request features (adaptive thinking,
effort, prompt caching) are sent only to Claude models. Grok is not reached
through that gateway URL; see [Running with Grok](#running-with-grok).

cfo.ai reads the telemetry from the MCP server, which runs on AWS at
`https://44-198-170-139.sslip.io/mcp`: an EC2 instance with Caddy in front for
HTTPS (a Let's Encrypt certificate via sslip.io), no tunnel. Setup, operation and
shutdown are in [DEPLOY.md](DEPLOY.md). The server itself listens only on
localhost, and Caddy proxies to it:

```bash
python -m upshift.mcp_server --host 127.0.0.1 --port 8787 --api-key <secret> --allow-host <your-public-hostname>
```

## Running with Grok

Grok is a first-class provider. Upshift calls the xAI API at
`https://api.x.ai/v1` (OpenAI-compatible chat completions) with the key in
`XAI_API_KEY`. Tool calls and JSON-schema structured output use the same
`ask` arguments as Claude. The lesson extracted after a kept edit is requested
as a JSON schema on Grok and on first-party Claude.

Text model ids, from the xAI model docs: `grok-4.7` (default; the code model),
`grok-4.6`, `grok-4.5`, `grok-4.3`, `grok-4.20-0309-reasoning`,
`grok-4.20-0309-non-reasoning`, `grok-4.20-multi-agent-0309`. List prices are
in `upshift/llm.py` (`XAI_PRICING`). Prompts of 200k tokens or more bill at
twice those rates.

```bash
cp .env.example .env
# set XAI_API_KEY. Leave ANTHROPIC_API_KEY empty and leave UPSHIFT_MODEL
# unset to default to grok-4.7. Or pin it:
#   UPSHIFT_MODEL=grok-4.7

python -m upshift run --target python-client --config graph+memory
```

The same command with the key only in the environment:

```bash
export XAI_API_KEY
export UPSHIFT_MODEL=grok-4.7
python -m upshift run --target python-client --config no-entire --workdir /tmp/upshift-grok
```

`UPSHIFT_BASE_URL` is the Anthropic-shaped gateway (Token Harbor), not xAI
and not Azure. `tokenharbor/grok-4.7` stays on that gateway. Override the
direct xAI host with `XAI_BASE_URL` only for another OpenAI-compatible
deployment of these model ids.

### Azure AI Foundry

Grok 4.7 deployed in Microsoft Foundry uses the same client. Set the project
or resource endpoint and the resource key. Requests go to
`<endpoint>/openai/v1/chat/completions` with an `api-key` header. Tool calls
and JSON-schema structured output are the same `ask` arguments as direct xAI.

The chat `model` is the **deployment name**. Foundry names the Grok 4.7
deployment `grok-4-7` (hyphens), not the catalog id `grok-4.7`. Leave
`AZURE_AI_DEPLOYMENT` unset and Upshift derives that name; set it when the
deployment was named something else.

```bash
# .env
AZURE_AI_ENDPOINT=https://<resource>.services.ai.azure.com/api/projects/<project>
AZURE_AI_API_KEY=<foundry-resource-key>
# AZURE_AI_DEPLOYMENT=grok-4-7
UPSHIFT_MODEL=grok-4.7

python -m upshift run --target python-client --config graph+memory
```

With those two Azure variables set and `XAI_API_KEY` empty, a `grok*` model
uses Foundry without `UPSHIFT_PROVIDER`. Set `UPSHIFT_PROVIDER=azure` to force
Foundry when a direct xAI key is also present, or `UPSHIFT_PROVIDER=xai` to
force `api.x.ai`.

## Layout

| Path | |
|---|---|
| `upshift/agent.py` | the loop: probe → blame → context → patch → verify → keep or roll back |
| `upshift/target.py` | the repo under migration: import probe, blame map, regression tests |
| `upshift/entire_cli.py` | Entire Graph and search |
| `upshift/trails.py` | Entire Trails and runner findings |
| `upshift/guard.py` | rejects patches that fake progress by deleting tests or assertions |
| `upshift/llm.py` | Claude and Grok clients, with token and cost accounting |
| `upshift/obs.py` | neatlogs instrumentation |
| `upshift/mcp_server.py` | the telemetry cfo.ai reads |
| `bench/` | target spec, baseline, codemod diff, Entire config |
| `evidence/runs/` | one JSONL per run: every file, attempt, rollback, token |

## Honest notes

- **Brain isn't used.** Entire documents a Brain memory feature, but it is not in
  CLI 0.11.4. Memory here is built from Entire search plus commit trailers.
- **One target repo.** The numbers are for one real codebase, not a benchmark
  suite.
- **Two models measured.** `claude-haiku-5.5` for the ablation,
  `deepseek-v4.1-flash` for an independent pass
  (`evidence/runs/deepseek/`). Both reach 199/199 from 31/199, which is why
  the result is credited to the harness rather than to one model. Costs for
  other models in `BUSINESS.md` are measured token counts at list price.
  Grok 4.7 was run once, `no-entire` only, through Azure AI Foundry. That
  arm was stopped at the time limit: 137/199 modules, 12/62 tests, status
  `cancelled`. See [Grok 4.7 via Azure AI Foundry](#grok-47-via-azure-ai-foundry-one-arm).
- **62 of 266 tests.** The rest need the hosted Steamship API and can't run
  offline; they're excluded as noise, not cherry-picked. On the wider offline
  suite the migrated code matches the v1 original — 74 passed either way, with
  one fewer failure after migration.
- **The last test was fixed by another agent, not by Upshift.** Upshift reached
  199/199 and 61/62 and quarantined
  `test_static_instance_methods` after three attempts. Codex found the
  `__init_subclass__` / `__pydantic_init_subclass__` fix that makes the
  unchanged test pass; an earlier draft of this repo claimed no such fix
  existed, which was wrong. See [`evidence/RECOVERY.md`](evidence/RECOVERY.md).
