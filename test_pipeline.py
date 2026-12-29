"""End-to-end contract for ``pipeline.py verify``.

The parent process must provide absolute paths in the environment:
  NODE     node executable
  LEAN     Lean 4 executable
  COMPASS  pstack Compass repository directory

Missing tools fail the test rather than skipping it: a skipped run is not evidence.
"""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PIPELINE = Path(__file__).resolve().parent / "pipeline.py"
TIMEOUT_SECONDS = 300

# Markers that must never reach stdout, stderr or any generated artifact.
UNIT_MARKER = "UNIT_SOURCE_MARKER_7f3a"
PROOF_MARKER = "proof_source_marker_9c1e"
ENV_MARKER = "ENV_VALUE_MARKER_4b8d"

UNIT_SOURCE = f'''import unittest


class SyntheticTest(unittest.TestCase):
    def test_addition(self):
        print("{UNIT_MARKER}")
        self.assertEqual(1 + 1, 2)
'''

PROOF_SOURCE = f"theorem {PROOF_MARKER} (n : Nat) : n + 0 = n := rfl\n"


class VerifyEndToEndTest(unittest.TestCase):
    def required_path(self, name, is_valid):
        value = os.environ.get(name, "")
        path = Path(value)
        if not value or not path.is_absolute() or not is_valid(path):
            self.fail(f"{name} must be set by the parent to a valid absolute path")
        return value

    def git(self, repo, env, *args):
        result = subprocess.run(
            ["git", *args],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
        )
        self.assertEqual(result.returncode, 0, f"git {args[0]}: {result.stderr}")
        return result.stdout.strip()

    def test_verify_without_review_stays_inspect(self):
        def is_executable(path):
            return path.is_file() and os.access(path, os.X_OK)

        node = self.required_path("NODE", is_executable)
        lean = self.required_path("LEAN", is_executable)
        compass = self.required_path("COMPASS", Path.is_dir)

        # Isolate git from the caller's repository, identity, signing and hooks.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            PIPELINE_TEST_CANARY=ENV_MARKER,
        )

        with tempfile.TemporaryDirectory(prefix="pipeline-e2e-") as temp:
            root = Path(temp)
            repo = root / "repo"
            out = root / "evidence"
            repo.mkdir()
            (repo / "test_unit.py").write_text(UNIT_SOURCE, encoding="utf-8")
            (repo / "Proof.lean").write_text(PROOF_SOURCE, encoding="utf-8")

            self.git(repo, env, "init", "--quiet")
            self.git(repo, env, "config", "user.name", "Synthetic Operator")
            self.git(repo, env, "config", "user.email", "operator@example.invalid")
            self.git(repo, env, "add", "test_unit.py", "Proof.lean")
            self.git(repo, env, "commit", "--quiet", "-m", "Synthetic fixture")
            revision = self.git(repo, env, "rev-parse", "HEAD")

            result = subprocess.run(
                [
                    sys.executable,
                    str(PIPELINE),
                    "verify",
                    "--repo",
                    str(repo),
                    "--out",
                    str(out),
                    "--limit",
                    "1",
                ],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=TIMEOUT_SECONDS,
            )

            # Exit 1 means "not approved"; it must not come from a crash.
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertNotIn("Traceback", result.stderr)

            # stdout is exactly one JSON status document.
            status = json.loads(result.stdout)
            evidence = json.loads(
                (out / "evidence.json").read_text(encoding="utf-8")
            )
            for name, document in (("status", status), ("evidence", evidence)):
                self.assertEqual(document["status"], "inspect")
                self.assertEqual(document["permission"], "unknown")
                self.assertEqual(document["revision"], revision)
                action = document["action"].lower()
                action = action.replace("_", " ").replace("-", " ")
                self.assertIn("independent review", action)

            # Real gate results. Compass may exit non-zero while review is absent.
            self.assertEqual(evidence["tests"]["count"], 1)
            self.assertEqual(evidence["tests"]["exit_code"], 0)
            self.assertEqual(evidence["proof"]["exit_code"], 0)
            self.assertIs(type(evidence["compass"]["exit_code"]), int)

            # The reviewer is given the revision and nothing else.
            request = json.loads(
                (out / "review-request.json").read_text(encoding="utf-8")
            )
            self.assertEqual(request, {"revision": revision})

            # No source, environment values or local paths leak anywhere.
            outputs = {"stdout": result.stdout, "stderr": result.stderr}
            for path in out.rglob("*"):
                if path.is_file():
                    outputs[str(path.relative_to(out))] = path.read_text(
                        encoding="utf-8", errors="replace"
                    )
            forbidden = {
                "unit test source": UNIT_MARKER,
                "proof source": PROOF_MARKER,
                "environment value": ENV_MARKER,
                "temp path": str(root),
                "resolved temp path": str(root.resolve()),
                "NODE path": node,
                "LEAN path": lean,
                "COMPASS path": compass,
            }
            for output_name, content in outputs.items():
                for label, value in forbidden.items():
                    self.assertNotIn(value, content)

            # Verification leaves the repository untouched.
            self.assertEqual(self.git(repo, env, "rev-parse", "HEAD"), revision)
            self.assertEqual(
                self.git(
                    repo, env, "status", "--porcelain",
                    "--untracked-files=all", "--ignored",
                ),
                "",
            )

            # Finalize the same run from an explicit, synthetic operator receipt.
            evidence_path = out / "evidence.json"
            decision_path = out / "decision.json"
            original_evidence = evidence_path.read_bytes()
            digest = hashlib.sha256(original_evidence).hexdigest()
            receipt = {
                "revision": revision,
                "provider": "antigravity",
                "model": "gemini-4-neon-high",
                "independent": True,
                "status": "pass",
                "axioms": "pass",
                "match": "pass",
                "negative": "pass",
            }

            def finalize(receipt_name, document):
                receipt_path = root / receipt_name
                receipt_path.write_text(json.dumps(document), encoding="utf-8")
                return subprocess.run(
                    [
                        sys.executable,
                        str(PIPELINE),
                        "finalize",
                        "--repo",
                        str(repo),
                        "--out",
                        str(out),
                        "--receipt",
                        str(receipt_path),
                        "--digest",
                        digest,
                    ],
                    cwd=root,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=TIMEOUT_SECONDS,
                )

            # A receipt for another revision is refused and decides nothing.
            stale = finalize(
                "stale-receipt.json", {**receipt, "revision": "0" * len(revision)}
            )
            self.assertEqual(stale.returncode, 2, stale.stderr)
            # argparse also exits 2, but without a JSON document on stdout.
            self.assertNotEqual(stale.stdout, "", stale.stderr)
            self.assertEqual(json.loads(stale.stdout)["reason"], "revision-mismatch")
            self.assertFalse(decision_path.exists())
            self.assertEqual(evidence_path.read_bytes(), original_evidence)

            # A matching receipt still leaves the decision to a human.
            final = finalize("receipt.json", receipt)
            self.assertEqual(final.returncode, 1, final.stderr)
            self.assertNotIn("Traceback", final.stderr)
            decision = json.loads(decision_path.read_text(encoding="utf-8"))
            for document in (json.loads(final.stdout), decision):
                self.assertEqual(document["permission"], "unknown")
                self.assertEqual(document["revision"], revision)
                action = document["action"].lower()
                action = action.replace("_", " ").replace("-", " ")
                self.assertIn("human decision", action)

            # Compass received the review under a neutral reviewer name.
            reviews = decision["compass"]["input"]["reviews"]
            self.assertEqual(len(reviews), 1)
            self.assertIn("agent-1", reviews[0].values())
            self.assertIn("pass", reviews[0].values())
            self.assertEqual(evidence_path.read_bytes(), original_evidence)


class RegressionTest(unittest.TestCase):
    COUNTS_SOURCE = '''import unittest


class SyntheticCountsTest(unittest.TestCase):
    def test_ordinary(self):
        self.assertEqual(1 + 1, 2)

    def test_skipped_and_failed_subtests(self):
        with self.subTest(part="skipped"):
            self.skipTest("synthetic skip")
        with self.subTest(part="failed"):
            self.assertEqual(1 + 1, 3)

    def test_skipped_subtests_only(self):
        for part in range(3):
            with self.subTest(part=part):
                self.skipTest("synthetic skip")
'''

    def load_pipeline(self):
        """Load by path: python -I keeps this directory off sys.path."""
        import importlib.util

        spec = importlib.util.spec_from_file_location("local_pipeline", PIPELINE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_counts(self):
        """Each test method counts once, however many subtests it reports."""
        pipeline = self.load_pipeline()
        with tempfile.TemporaryDirectory(prefix="pipeline-counts-") as root:
            root = Path(root).resolve()
            repo, temp = root / "repo", root / "temp"
            repo.mkdir()
            temp.mkdir()
            (repo / "test_unit.py").write_text(self.COUNTS_SOURCE, encoding="utf-8")
            env, _ = pipeline.child_envs(temp)
            counts = pipeline.run_tests(repo, env, temp, 3)
        self.assertEqual(
            counts,
            {"total": 3, "passed": 1, "skipped": 1, "failed": 1, "exitCode": 1},
        )

    # Runs in a child so that the file size limit never applies to this process.
    LIMITED_WRITE = '''
import errno, importlib.util, json, resource, signal, sys
from pathlib import Path

spec = importlib.util.spec_from_file_location("local_pipeline", sys.argv[1])
pipeline = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pipeline)

signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
_, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
resource.setrlimit(resource.RLIMIT_FSIZE, (32, hard))
try:
    pipeline.write_json(Path(sys.argv[2]), json.loads(sys.argv[3]))
except OSError as error:
    print(errno.errorcode.get(error.errno, error.errno))
else:
    print("written")
'''

    def test_atomic_decision(self):
        """A decision is published whole and once, or not at all."""
        pipeline = self.load_pipeline()
        document = {"synthetic": "x" * 256}
        expected = (json.dumps(document, indent=2, sort_keys=True) + "\n").encode()
        with tempfile.TemporaryDirectory(prefix="pipeline-decision-") as temp:
            directory = Path(temp).resolve()
            path = directory / "decision.json"

            child = subprocess.run(
                [sys.executable, "-IB", "-c", self.LIMITED_WRITE,
                 str(PIPELINE), str(path), json.dumps(document)],
                cwd=directory,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=TIMEOUT_SECONDS,
            )
            self.assertEqual(child.returncode, 0, child.stderr)
            self.assertEqual(child.stdout.strip(), "EFBIG")
            self.assertFalse(os.path.lexists(path), "partial decision published")
            self.assertEqual(os.listdir(directory), [], "temporary file left behind")

            # The failed attempt does not block a complete one.
            digest = pipeline.write_json(path, document)
            self.assertEqual(path.read_bytes(), expected)
            self.assertEqual(digest, hashlib.sha256(expected).hexdigest())

            # A second publication is refused and changes nothing.
            with self.assertRaises(FileExistsError):
                pipeline.write_json(path, {"synthetic": "second"})
            self.assertEqual(path.read_bytes(), expected)
            self.assertEqual(os.listdir(directory), ["decision.json"])


if __name__ == "__main__":
    unittest.main()
