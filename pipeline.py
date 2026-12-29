#!/usr/bin/env python3
"""Local evidence pipeline: unit tests -> Lean 4 -> Compass -> human decision.

verify runs the fixed entries test_unit.py and Proof.lean of a clean, trusted git
repository and records evidence for an independent review. finalize adds one
operator receipt to that evidence without rerunning anything. Neither approves.

Environment: NODE, LEAN (executables) and COMPASS (directory), absolute paths.
finalize does not need LEAN.
Exit codes: 1 = evidence recorded, human action needed; 2 = refused or failed.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

MAX_TESTS = 10
GIT_SECONDS = GATE_SECONDS = 30
TEST_SECONDS = LEAN_SECONDS = 120
MAX_EVIDENCE_BYTES = 1024 * 1024
MAX_RECEIPT_BYTES = 4096

REVISION = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
CLAIMS = ("axioms", "match", "negative")
REVIEW_ACTION = "request independent review"
REPAIR_ACTION = "repair, commit and verify into a new output directory"
UNKNOWN_ACTION = "resolve unknown claims, then verify into a new output directory"
HUMAN_ACTION = "human decision"

SAFE_PATH = "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"
DEAD_PROXY = "http://127.0.0.1:9"  # Best effort: stops elan toolchain downloads.

# Relative to COMPASS.
COMPASS_ENTRY = "bin/pstack-evidence"
COMPASS_PINS = {
    COMPASS_ENTRY: "865079a24a6356207938461f6614aaaeda2b2405f99f7c7d081453c0ac6b97f2",
    "workflow.js": "8c9b5b110525f7baf99aa4b523849024aa7eb3b5335f72fc534a953d4a77f1dc",
    "core.js": "229b27f09490d048286d897a85ce86569b9e4eeb0068174586812aec9f2d90e4",
}

# Runs in an isolated child. Reports through a file, so test output is discarded.
RUNNER = r"""
import json, sys, unittest

repo, limit, report = sys.argv[1], int(sys.argv[2]), sys.argv[3]

def finish(code, **data):
    with open(report, "x", encoding="utf-8") as stream:
        json.dump(data, stream)
    sys.exit(code)

class Result(unittest.TestResult):
    # One outcome per started case: failed, else skipped, else passed.
    passes = skips = 0
    def marks(self):
        bad = len(self.failures) + len(self.errors) + len(self.unexpectedSuccesses)
        return bad, len(self.skipped) + len(self.expectedFailures)
    def startTest(self, test):
        super().startTest(test)
        self.before, self.succeeded = self.marks(), False
    def addSuccess(self, test):
        super().addSuccess(test)
        self.succeeded = True
    def stopTest(self, test):
        super().stopTest(test)
        bad, skip = self.marks()
        if bad > self.before[0]:
            return
        if skip > self.before[1]:
            self.skips += 1
        elif self.succeeded:
            self.passes += 1

sys.path.insert(0, repo)
loader = unittest.TestLoader()
suite = loader.loadTestsFromName("test_unit")
if loader.errors:
    sys.exit(4)
total = suite.countTestCases()
if not 1 <= total <= limit:
    finish(3, ran=False, total=total)

result = Result()
suite.run(result)
if result.testsRun > total:
    sys.exit(4)
# Everything else failed, including cases that never started. Errors in class or
# module fixtures belong to no case, so wasSuccessful also guards the exit code.
passed, skipped = result.passes, result.skips
finish(0 if passed == total and result.wasSuccessful() else 1, ran=True, total=total,
       passed=passed, failed=total - passed - skipped, skipped=skipped)
"""


class Stop(Exception):
    """Fail closed. The message is a fixed code that is safe to print."""


def run(name, argv, cwd, env, seconds, data=None, capture=False):
    """Run without a shell; return (exit code, stdout). Logs are discarded."""
    try:
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL if data is None else subprocess.PIPE,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        raise Stop(f"{name}-not-started") from None
    try:
        output, _ = process.communicate(data, timeout=seconds)
    except subprocess.TimeoutExpired:
        raise Stop(f"{name}-timeout") from None
    finally:
        # Also ends background processes that outlive the child.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        process.wait()
    code = process.returncode
    return (code if code >= 0 else 128 - code), (output or b"")


def tool(name, directory=False):
    path = Path(os.environ.get(name, ""))
    valid = path.is_dir() if directory else path.is_file() and os.access(path, os.X_OK)
    if not path.is_absolute() or not valid:
        raise Stop(f"{name.lower()}-path-invalid")
    return path.resolve() if directory else path


def check_pins(compass):
    for name, expected in COMPASS_PINS.items():
        try:
            actual = hashlib.sha256((compass / name).read_bytes()).hexdigest()
        except OSError:
            raise Stop("compass-file-unreadable") from None
        if actual != expected:
            raise Stop("compass-pin-mismatch")


def git(repo, env, *args):
    executable = shutil.which("git", path=SAFE_PATH)
    if executable is None:
        raise Stop("git-not-found")
    argv = [executable, "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]
    code, output = run("git", argv + list(args), repo, env, GIT_SECONDS, capture=True)
    if code != 0:
        raise Stop("git-failed")
    return os.fsdecode(output).rstrip("\n")


def clean_revision(repo, env):
    """Return HEAD only if repo is a git root with nothing changed or ignored."""
    if not os.path.samefile(git(repo, env, "rev-parse", "--show-toplevel"), repo):
        raise Stop("repo-not-git-root")
    revision = git(repo, env, "rev-parse", "--verify", "HEAD^{commit}")
    if not REVISION.fullmatch(revision):
        raise Stop("revision-invalid")
    if git(repo, env, "status", "--porcelain", "--untracked-files=all",
           "--ignored", "--ignore-submodules=none"):
        raise Stop("repo-not-clean")
    # Skip-worktree and assume-unchanged entries would hide changes from status.
    if any(not line.startswith("H ")
           for line in git(repo, env, "ls-files", "-v").splitlines()):
        raise Stop("repo-hides-changes")
    return revision


def run_tests(repo, env, temp, limit):
    report = temp / "tests.json"
    argv = [sys.executable, "-I", "-B", "-c", RUNNER, str(repo), str(limit), str(report)]
    code, _ = run("tests", argv, repo, env, TEST_SECONDS)
    try:
        counts = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise Stop("tests-not-reported") from None
    if not counts.pop("ran"):
        raise Stop("test-count-out-of-range")
    if code == 0 and counts["passed"] != counts["total"]:
        raise Stop("tests-inconsistent")
    return {**counts, "exitCode": code}


def run_gate(node, compass, env, temp, gate_input):
    argv = [str(node), "--permission", f"--allow-fs-read={compass}",
            str(compass / COMPASS_ENTRY)]
    check_pins(compass)
    code, output = run("gate", argv, temp, env, GATE_SECONDS,
                       data=json.dumps(gate_input).encode(), capture=True)
    check_pins(compass)
    if code not in (0, 1):
        raise Stop("gate-failed")
    try:
        document = json.loads(output)
        kind = document["workflow"]["kind"]
    except (ValueError, KeyError, TypeError):
        raise Stop("gate-output-invalid") from None
    if (code, kind) not in ((0, "recorded"), (1, "inspect"), (1, "repair")):
        raise Stop("gate-output-invalid")
    return code, kind, document


def gate_request(revision, tests, lean_code, claims=None, reviews=()):
    """Build the Compass input. Permission is never anything but unknown."""
    return {
        "revision": revision,
        "tests": {"revision": revision, **tests},
        "lean": {"revision": revision, "exitCode": lean_code,
                 **(claims or dict.fromkeys(CLAIMS, "unknown"))},
        "reviews": list(reviews),
        "permission": "unknown",
    }


def write_json(path, document):
    """Publish path whole and once; return the SHA256 of the bytes written.

    The filesystem must support hard links: os.link publishes atomically and raises
    FileExistsError instead of overwriting. There is no fallback. Abrupt termination
    can leave a .staging-* file next to path; it is never a published result.
    """
    data = (json.dumps(document, indent=2, sort_keys=True) + "\n").encode()
    descriptor, staging = tempfile.mkstemp(prefix=".staging-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(staging, path)
    finally:
        # A failed cleanup must not hide an error or deny a completed publication.
        try:
            os.unlink(staging)
        except OSError:
            pass
    return hashlib.sha256(data).hexdigest()


def read_file(path, limit, name):
    """Read a small regular file without following a symlink."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise Stop(f"{name}-not-regular-file")
            data = stream.read(limit + 1)
    except OSError:
        raise Stop(f"{name}-unreadable") from None
    if len(data) > limit:
        raise Stop(f"{name}-too-large")
    return data


def parse_json(data, name):
    """Parse UTF-8 JSON, refusing duplicate keys and NaN or Infinity."""
    def unique(pairs):
        document = dict(pairs)
        if len(document) != len(pairs):
            raise ValueError("duplicate key")
        return document

    def refuse(constant):
        raise ValueError(constant)

    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=unique,
                          parse_constant=refuse)
    except (ValueError, RecursionError):
        raise Stop(f"{name}-not-strict-json") from None


def check_receipt(receipt):
    keys = {"revision", "provider", "model", "independent", "status", *CLAIMS}
    if not (
        type(receipt) is dict
        and set(receipt) == keys
        and type(receipt["revision"]) is str
        and REVISION.fullmatch(receipt["revision"])
        and receipt["provider"] == "antigravity"
        and receipt["model"] == "gemini-4-neon-high"
        and receipt["independent"] is True
        and receipt["status"] in ("pass", "fail")
        and all(receipt[claim] in ("pass", "fail", "unknown") for claim in CLAIMS)
    ):
        raise Stop("receipt-invalid")


def check_evidence(evidence):
    """Accept only what verify writes for a passing run; return its test counts."""
    try:
        revision, limit = evidence["revision"], evidence["limit"]
        total = evidence["tests"]["count"]
        lean_version = evidence["proof"]["lean_version"]
        output = evidence["compass"]["output"]
        tests = {"total": total, "passed": total, "failed": 0, "skipped": 0,
                 "exitCode": 0}
        expected = {
            "status": "inspect",
            "action": REVIEW_ACTION,
            "permission": "unknown",
            "revision": revision,
            "limit": limit,
            "tests": {"count": total, "passed": total, "failed": 0, "skipped": 0,
                      "exit_code": 0},
            "proof": {"exit_code": 0, "lean_version": lean_version},
            "compass": {"exit_code": 1, "input": gate_request(revision, tests, 0),
                        "output": output},
        }
        # Compared as text because True == 1 and 1.0 == 1 in Python.
        valid = (
            json.dumps(evidence, sort_keys=True) == json.dumps(expected, sort_keys=True)
            and REVISION.fullmatch(revision)
            and type(total) is int
            and type(limit) is int
            and 1 <= total <= limit <= MAX_TESTS
            and type(lean_version) is str
            and output["workflow"]["kind"] == "inspect"
        )
    except (KeyError, TypeError):
        valid = False
    if not valid:
        raise Stop("evidence-failed-or-inconsistent")
    return tests


def resolve_paths(args):
    try:
        repo = Path(args.repo).resolve(strict=True)
        out = Path(args.out).parent.resolve(strict=True) / Path(args.out).name
    except OSError:
        raise Stop("path-invalid") from None
    if out.name in ("", ".."):
        raise Stop("path-invalid")
    if out == repo or repo in out.parents:
        raise Stop("output-inside-repo")
    return repo, out


def child_envs(temp):
    """Return (general, git) environments. Children inherit nothing else."""
    env = {
        "PATH": SAFE_PATH, "HOME": str(temp), "TMPDIR": str(temp), "LC_ALL": "C.UTF-8",
        "http_proxy": DEAD_PROXY, "https_proxy": DEAD_PROXY, "all_proxy": DEAD_PROXY,
        "HTTPS_PROXY": DEAD_PROXY, "ALL_PROXY": DEAD_PROXY,
    }
    return env, {**env, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                 "GIT_NO_REPLACE_OBJECTS": "1", "GIT_OPTIONAL_LOCKS": "0"}


def verify(args, temp):
    node, lean, compass = tool("NODE"), tool("LEAN"), tool("COMPASS", directory=True)
    check_pins(compass)
    repo, out = resolve_paths(args)
    env, git_env = child_envs(temp)
    # An elan shim finds its installed toolchains through these.
    lean_env = {**env, **{k: os.environ[k] for k in ("HOME", "ELAN_HOME") if k in os.environ}}

    revision = clean_revision(repo, git_env)
    proof = repo / "Proof.lean"
    for path in (repo / "test_unit.py", proof):
        if path.is_symlink() or not path.is_file():
            raise Stop("entry-file-missing")

    # Lean runs outside the repo so a lean-toolchain file cannot select a toolchain.
    code, output = run("lean", [str(lean), "--version"], temp, lean_env,
                       LEAN_SECONDS, capture=True)
    version = re.search(rb"version (4\.[0-9A-Za-z.\-]+)", output)
    if code != 0 or not version:
        raise Stop("lean-4-unavailable")

    # Reserve the run. The directory stays even on failure, so it cannot be reused.
    try:
        out.mkdir(mode=0o700)
    except FileExistsError:
        raise Stop("output-exists") from None
    except OSError:
        raise Stop("output-not-created") from None

    tests = run_tests(repo, env, temp, args.limit)
    # warningAsError makes a proof that uses sorry fail.
    lean_code, _ = run("lean", [str(lean), "-DwarningAsError=true", str(proof)],
                       temp, lean_env, LEAN_SECONDS)
    gate_input = gate_request(revision, tests, lean_code)
    gate_code, kind, gate_output = run_gate(node, compass, env, temp, gate_input)
    if kind == "recorded":
        raise Stop("gate-recorded-without-review")
    if clean_revision(repo, git_env) != revision:
        raise Stop("revision-changed")

    passed = tests["exitCode"] == 0 and lean_code == 0
    inspect = passed and kind == "inspect"
    status = {
        "status": "inspect" if inspect else "repair",
        "action": REVIEW_ACTION if inspect else REPAIR_ACTION,
        "permission": "unknown",
        "revision": revision,
    }
    if inspect:
        write_json(out / "review-request.json", {"revision": revision})
    # Written last: a directory without evidence.json is an incomplete run.
    digest = write_json(out / "evidence.json", {
        **status,
        "limit": args.limit,
        "tests": {"count": tests["total"], "passed": tests["passed"],
                  "failed": tests["failed"], "skipped": tests["skipped"],
                  "exit_code": tests["exitCode"]},
        "proof": {"exit_code": lean_code, "lean_version": version.group(1).decode()},
        "compass": {"exit_code": gate_code, "input": gate_input, "output": gate_output},
    })
    return {**status, "evidence_sha256": digest}


def finalize(args, temp):
    """Combine recorded evidence with one receipt. Never runs tests or Lean."""
    if not re.fullmatch(r"[0-9a-f]{64}", args.digest):
        raise Stop("digest-invalid")
    node, compass = tool("NODE"), tool("COMPASS", directory=True)
    repo, out = resolve_paths(args)
    if out.is_symlink() or not out.is_dir():
        raise Stop("output-invalid")
    decision_path = out / "decision.json"
    if os.path.lexists(decision_path):
        raise Stop("decision-exists")

    # The digest was kept outside the output directory, so check it before parsing.
    evidence_path = out / "evidence.json"
    evidence_data = read_file(evidence_path, MAX_EVIDENCE_BYTES, "evidence")
    if hashlib.sha256(evidence_data).hexdigest() != args.digest:
        raise Stop("digest-mismatch")
    evidence = parse_json(evidence_data, "evidence")
    tests = check_evidence(evidence)
    revision = evidence["revision"]

    receipt_data = read_file(args.receipt, MAX_RECEIPT_BYTES, "receipt")
    receipt = parse_json(receipt_data, "receipt")
    check_receipt(receipt)
    if receipt["revision"] != revision:
        raise Stop("revision-mismatch")

    env, git_env = child_envs(temp)
    if clean_revision(repo, git_env) != revision:
        raise Stop("head-mismatch")

    claims = {claim: receipt[claim] for claim in CLAIMS}
    review = {"agent": "agent-1", "revision": revision, "independent": True,
              "status": receipt["status"]}
    gate_input = gate_request(revision, tests, 0, claims, [review])
    gate_code, kind, gate_output = run_gate(node, compass, env, temp, gate_input)

    if clean_revision(repo, git_env) != revision:
        raise Stop("head-mismatch")
    if read_file(evidence_path, MAX_EVIDENCE_BYTES, "evidence") != evidence_data:
        raise Stop("evidence-changed")

    verdicts = {receipt["status"], *claims.values()}
    if kind == "repair" or "fail" in verdicts:
        state, action = "repair", REPAIR_ACTION
    elif verdicts == {"pass"}:
        state, action = "inspect", HUMAN_ACTION
    else:
        state, action = "inspect", UNKNOWN_ACTION
    status = {"status": state, "action": action, "permission": "unknown",
              "revision": revision, "evidence_sha256": args.digest}
    try:
        write_json(decision_path, {
            **status,
            "receipt": receipt,
            "receipt_sha256": hashlib.sha256(receipt_data).hexdigest(),
            "compass": {"exit_code": gate_code, "input": gate_input,
                        "output": gate_output},
        })
    except FileExistsError:
        raise Stop("decision-exists") from None
    return status


def main():
    parser = argparse.ArgumentParser(description="Local evidence pipeline")
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("verify", help="run the gates and record evidence")
    command.add_argument("--repo", required=True, help="clean, trusted git root")
    command.add_argument("--out", required=True, help="new directory outside the repo")
    command.add_argument("--limit", required=True, type=int, metavar="N",
                         choices=range(1, MAX_TESTS + 1),
                         help=f"most test cases allowed, 1 to {MAX_TESTS}")
    command.set_defaults(handler=verify)
    command = commands.add_parser("finalize", help="add an operator review receipt")
    command.add_argument("--repo", required=True, help="the verified git root")
    command.add_argument("--out", required=True, help="output directory from verify")
    command.add_argument("--receipt", required=True, help="review receipt JSON file")
    command.add_argument("--digest", required=True,
                         help="evidence_sha256 as printed by verify")
    command.set_defaults(handler=finalize)
    args = parser.parse_args()

    os.umask(0o077)
    try:
        with tempfile.TemporaryDirectory(prefix="pipeline-") as temp:
            status, code = args.handler(args, Path(temp).resolve()), 1
    except Stop as stop:
        reason = str(stop)
    except KeyboardInterrupt:
        reason = "interrupted"
    except Exception:  # A traceback could expose paths or source.
        reason = "internal-error"
    else:
        reason = None
    if reason:
        status, code = {"status": "error", "reason": reason, "permission": "unknown",
                        "action": "resolve the reason before a new run"}, 2
    print(json.dumps(status, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
