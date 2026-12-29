# Herucchi Pipeline

[English](README.md) · [日本語](README.ja.md)

Collect Python test results, Lean 4 checks and an independent review for **one Git commit**. The final decision stays with you.

`verify` → save the digest → independent review → `finalize` → **human decision**

> [!IMPORTANT]
> Use only trusted repositories. This is not a sandbox. The CLI never calls a model, approves a change, pushes or publishes. **Exit 1 can mean the checks passed** — read `status` and `action`.

[Setup](#requirements) · [Workflow](#workflow) · [Results](#results) · [Review of two fixes](REVIEW.md)

## Requirements

- Python 3 (standard library only), git, Lean 4, and a Node version that supports `--permission`
- These absolute paths in the environment:
  - `NODE`: the Node executable
  - `LEAN`: the Lean 4 executable (only `verify` needs it)
  - `COMPASS`: the pstack Compass directory, whose three pinned files must match the SHA256 values in `pipeline.py`
- A target git repository that you trust, with `test_unit.py` and `Proof.lean` in its root and nothing uncommitted, untracked or ignored in the tree

Set the paths in the shell where you run the CLI. The output directory must support hard links.

```sh
export NODE=/abs/node
export LEAN=/abs/lean
export COMPASS=/abs/compass
```

## Workflow

### 1. Write with Claude

Work in the target repository with Claude Code, using Opus 5.6 at high effort. Read the diff yourself, then commit it. `verify` runs this code, so review it first.

### 2. Verify

```sh
python3 pipeline.py verify --repo /abs/repo --out /abs/new-output-dir --limit 1
```

`--limit` is the most test cases allowed, from 1 to 10. If there are none or too many, no tests run. Skipped tests and expected failures don't count as passes.

The output directory must be new and outside the repository. It is reserved before the tests start and can't be reused, even if the run fails.

| File | Content |
|---|---|
| `evidence.json` | Results, plus the exact Compass input and output. If it's missing, the run is incomplete. |
| `review-request.json` | The revision to review. Written only when the status is `inspect`. |

**Copy `evidence_sha256` from stdout and keep it outside the output directory.** `finalize` uses it to detect changed evidence. A hash recomputed later from the file can't do that.

### 3. Review with Antigravity

Do this by hand, in a fresh Antigravity session using Gemini 4 Neon High. Doing so shares the code with that service, so decide first whether that's acceptable. Give it the revision and the code, but not Claude's conclusions. For example:

> Review revision `<sha>` independently. Do not modify the repository. Report pass, fail or unknown, with reasons, for each of these:
> - axioms: the proof depends only on acceptable axioms, with no `sorry`
> - match: the theorem states what the code is meant to guarantee
> - negative: deliberately broken variants are rejected by the tests or the proof
>
> Then give an overall pass or fail.

### 4. Write the receipt

Read the review, then record its result yourself in a file outside the repository:

```json
{
  "revision": "<full commit sha>",
  "provider": "antigravity",
  "model": "gemini-4-neon-high",
  "independent": true,
  "status": "pass",
  "axioms": "pass",
  "match": "pass",
  "negative": "pass"
}
```

All eight keys are required and no others are allowed. `status` is `pass` or `fail`. The three claims are `pass`, `fail` or `unknown`. The other values are fixed, apart from the revision. Use `unknown` for anything the review didn't establish.

### 5. Finalize

Set `EVIDENCE_SHA256` to the original digest from step 2. Use the same output directory.

```sh
python3 pipeline.py finalize --repo /abs/repo --out /abs/new-output-dir \
  --receipt /abs/receipt.json --digest "$EVIDENCE_SHA256"
```

This runs Compass again with the review included and writes `decision.json`. It doesn't rerun the tests or Lean, and it leaves `evidence.json` unchanged. The repository must still be clean and at the verified revision. Each run can be finalized once.

### 6. Decide

`human decision` means that every recorded check and claim passed. It isn't an approval. Merging and publishing remain your decision and happen outside this tool.

## Results

Each accepted command prints one JSON document to stdout.

| Exit | Status | Meaning |
|---|---|---|
| 1 | `inspect` | Nothing failed. `action` says what is needed: an independent review, resolving unknown claims, or a human decision. |
| 1 | `repair` | A check, a claim or Compass reported a problem. Fix it, commit, and verify into a new directory. |
| 2 | `error` | Refused or failed. `reason` is a fixed code. |

Invalid command-line arguments also exit 2, with a usage message on stderr and no JSON.

## Budgets

| Item | Limit |
|---|---|
| Test cases | `--limit`, at most 10 |
| Unit test run | 120 s |
| Each Lean call | 120 s |
| Each git or Compass call | 30 s |
| Receipt | 4 KiB |
| Evidence read by `finalize` | 1 MiB |

The pipeline spends no model tokens. Set and track budgets for Claude and Antigravity in those tools.

## Trust limitations

- **The code under test isn't sandboxed.** Tests and Lean files run with your user's file and network access. Environment filtering and dead proxy settings reduce accidents but don't contain hostile code. Importing `test_unit.py` runs its top-level code even if the test count is then refused.
- **The receipt is your statement.** The pipeline checks its format and revision. It can't confirm that Antigravity ran, which model was used, or that the review was independent.
- **The digest detects changes; it isn't a signature.** It helps only if you copied it from the original `verify` output.
- **Compass is only partly pinned.** Three files are checked, but not anything else they load, nor the Node, Lean, git and Python executables.
- **A Lean exit code of 0 is limited evidence.** Warnings are treated as errors, so an ordinary `sorry` fails, but a file can change that option. The axioms and the meaning of the theorem need the independent review.
- **Logs are discarded.** To diagnose a failure, run the tests or Lean yourself.

## Test the pipeline itself

```sh
NODE=/abs/node LEAN=/abs/lean COMPASS=/abs/compass python3 -m unittest -v test_pipeline
```