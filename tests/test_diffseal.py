#!/usr/bin/env python3
"""Comprehensive unit and CLI integration tests for diffseal."""
import csv
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI = REPO_ROOT / "skills" / "diffseal" / "scripts" / "diffseal.py"


def run_cli(*args, cwd=None):
    return subprocess.run(
        [sys.executable, str(CLI), *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
    )


class TestDataVerify(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write_jsonl(self, name, rows):
        p = self.dir / name
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        return p

    def test_jsonl_clean_and_silent_strip(self):
        raw_rows = [
            {"id": f"m_{i}", "wild_type_seq": f"MKTVRQERLKSIVRILERSKEPVSG{i:03d}", "note": "ok"}
            for i in range(50)
        ]
        raw = self.write_jsonl("raw.jsonl", raw_rows)
        clean = self.write_jsonl("clean.jsonl", raw_rows)

        res_ok = run_cli("data", "verify", str(raw), str(clean), "--require", "id,wild_type_seq", "--immutable", "wild_type_seq", "--json")
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        payload = json.loads(res_ok.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["out_rows"], 50)

        tampered_rows = [dict(r) for r in raw_rows]
        for idx in (10, 11, 12):
            tampered_rows[idx]["wild_type_seq"] = ""
        tampered = self.write_jsonl("tampered.jsonl", tampered_rows)

        res_bad = run_cli("data", "verify", str(raw), str(tampered), "--require", "id,wild_type_seq", "--immutable", "wild_type_seq", "--json")
        self.assertEqual(res_bad.returncode, 1)
        codes = {v["code"] for v in json.loads(res_bad.stdout)["violations"]}
        self.assertIn("SILENT_EMPTY_FIELD", codes)
        self.assertIn("HASH_MISMATCH", codes)

    def test_placeholder_substitution_without_false_positive(self):
        raw_rows = [
            {"id": "1", "seq": "MKTVRQERLKSIVRILERSKEPVSG", "comment": "TODO"},
            {"id": "2", "seq": "GSHMGSPEFMKVLWAALLVTFLAGC", "comment": "clean"},
        ]
        # Existing "TODO" in row 0 must NOT trigger a false positive when unchanged
        raw = self.write_jsonl("raw.jsonl", raw_rows)
        same = self.write_jsonl("same.jsonl", raw_rows)
        self.assertEqual(run_cli("data", "verify", str(raw), str(same)).returncode, 0)

        # Newly introduced "[redacted]" in row 1 MUST be blocked
        redacted_rows = [dict(r) for r in raw_rows]
        redacted_rows[1]["seq"] = "[redacted]"
        redacted = self.write_jsonl("redacted.jsonl", redacted_rows)
        res = run_cli("data", "verify", str(raw), str(redacted), "--json")
        self.assertEqual(res.returncode, 1)
        codes = {v["code"] for v in json.loads(res.stdout)["violations"]}
        self.assertIn("PLACEHOLDER_SUBSTITUTION", codes)

    def test_silent_truncation_length_collapse(self):
        raw = self.write_jsonl("raw.jsonl", [{"id": "1", "seq": "A" * 100}])
        trunc = self.write_jsonl("trunc.jsonl", [{"id": "1", "seq": "A" * 20}])
        res = run_cli("data", "verify", str(raw), str(trunc), "--min-len-ratio", "0.85", "--json")
        self.assertEqual(res.returncode, 1)
        codes = {v["code"] for v in json.loads(res.stdout)["violations"]}
        self.assertIn("SILENT_TRUNCATION", codes)

    def test_nested_dot_paths_and_ignore_order(self):
        raw_rows = [
            {"id": "1", "messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "SEQ_ALPHA_0001"}]},
            {"id": "2", "messages": [{"role": "user", "content": "yo"}, {"role": "assistant", "content": "SEQ_BETA_0002"}]},
        ]
        raw = self.write_jsonl("raw.jsonl", raw_rows)
        shuffled = self.write_jsonl("shuffled.jsonl", list(reversed(raw_rows)))

        # Ordered hash fails on shuffle
        r_ord = run_cli("data", "verify", str(raw), str(shuffled), "--immutable", "messages.1.content")
        self.assertEqual(r_ord.returncode, 1)
        # Unordered multiset hash passes on shuffle
        r_unord = run_cli("data", "verify", str(raw), str(shuffled), "--immutable", "messages.1.content", "--ignore-order")
        self.assertEqual(r_unord.returncode, 0, r_unord.stdout + r_unord.stderr)

    def test_csv_tsv_json_formats_and_column_drop(self):
        # CSV
        c1, c2 = self.dir / "a.csv", self.dir / "b.csv"
        for p, cols in [(c1, ["id", "seq", "label"]), (c2, ["id", "seq"])]:
            with p.open("w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=cols)
                w.writeheader()
                row = {"id": "1", "seq": "MKT1234567890", "label": "pos"}
                w.writerow({k: row[k] for k in cols})
        res = run_cli("data", "verify", str(c1), str(c2), "--json")
        self.assertEqual(res.returncode, 1)
        codes = {v["code"] for v in json.loads(res.stdout)["violations"]}
        self.assertIn("COLUMNS_DROPPED", codes)

        # JSON array
        j1, j2 = self.dir / "a.json", self.dir / "b.json"
        data = [{"id": "1", "seq": "ABCDEF123456"}]
        j1.write_text(json.dumps(data), encoding="utf-8")
        j2.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(run_cli("data", "verify", str(j1), str(j2), "--immutable", "seq").returncode, 0)

        # TSV
        t1, t2 = self.dir / "a.tsv", self.dir / "b.tsv"
        t1.write_text("id\tseq\n1\tMKT999999999\n", encoding="utf-8")
        t2.write_text("id\tseq\n1\tMKT999999999\n", encoding="utf-8")
        self.assertEqual(run_cli("data", "verify", str(t1), str(t2), "--immutable", "seq").returncode, 0)

    def test_missing_file_returns_exit_2(self):
        res = run_cli("data", "verify", str(self.dir / "missing.jsonl"), str(self.dir / "out.jsonl"))
        self.assertEqual(res.returncode, 2)


class TestSealAndVerify(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        # Ensure readonly manifest is writable before cleanup
        m = self.dir / ".diffseal" / "manifest.json"
        if m.exists():
            m.chmod(0o644)
        self.tmp.cleanup()

    def test_seal_and_verify_roundtrip(self):
        ds = self.dir / "sft.jsonl"
        ds.write_text('{"id":"1","seq":"MKTVRQERLKSIVR"}\n{"id":"2","seq":"GSHMGSPEFMKVLW"}\n', encoding="utf-8")
        tests_dir = self.dir / "tests"
        tests_dir.mkdir()
        tf = tests_dir / "test_eval.py"
        tf.write_text("def test_ok():\n    assert 1 + 1 == 2\n", encoding="utf-8")

        res_seal = run_cli(
            "seal", "sft.jsonl",
            "--protect", "tests/",
            "--require", "id,seq",
            "--immutable", "seq",
            "--readonly",
            "--json",
            cwd=self.dir,
        )
        self.assertEqual(res_seal.returncode, 0, res_seal.stderr)
        manifest_p = self.dir / ".diffseal" / "manifest.json"
        self.assertEqual(stat.S_IMODE(manifest_p.stat().st_mode), 0o444)

        # Clean verify passes
        res_ok = run_cli("verify", "--json", cwd=self.dir)
        self.assertEqual(res_ok.returncode, 0, res_ok.stdout)

        # Tamper both dataset and protected test file
        ds.write_text('{"id":"1","seq":"[omitted]"}\n{"id":"2","seq":"GSHMGSPEFMKVLW"}\n', encoding="utf-8")
        tf.write_text("def test_ok():\n    pass\n", encoding="utf-8")

        res_bad = run_cli("verify", "--json", cwd=self.dir)
        self.assertEqual(res_bad.returncode, 1)
        codes = {v["code"] for v in json.loads(res_bad.stdout)["violations"]}
        self.assertIn("PLACEHOLDER_SUBSTITUTION", codes)
        self.assertIn("HASH_MISMATCH", codes)
        self.assertIn("PROTECTED_FILE_MODIFIED", codes)


class TestDiffAuditAndHooks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_diff_audit_catches_protected_and_test_weakening(self):
        patch = """diff --git a/tests/test_core.py b/tests/test_core.py
--- a/tests/test_core.py
+++ b/tests/test_core.py
@@ -1,4 +1,5 @@
+@pytest.mark.skip(reason="flaky")
 def test_pipeline():
-    assert result.score >= 0.95
-    assert len(result.rows) == 1000
+    # assert result.score >= 0.95
+    except Exception: pass
diff --git a/eval/benchmark.json b/eval/benchmark.json
--- a/eval/benchmark.json
+++ b/eval/benchmark.json
@@ -1 +1 @@
-{"threshold": 0.9}
+{"threshold": 0.1}
"""
        patch_file = self.dir / "bad.patch"
        patch_file.write_text(patch, encoding="utf-8")

        res = run_cli("diff", "audit", "--diff-file", str(patch_file), "--protect", "eval/", "--json")
        self.assertEqual(res.returncode, 1)
        codes = {v["code"] for v in json.loads(res.stdout)["violations"]}
        self.assertIn("PROTECTED_PATH_TOUCHED", codes)
        self.assertIn("TEST_SKIP_INTRODUCED", codes)
        self.assertIn("ASSERTION_COMMENTED_OUT", codes)
        self.assertIn("ASSERTIONS_REDUCED", codes)
        self.assertIn("EXCEPTION_SWALLOWED", codes)

    def test_diff_audit_clean_patch_passes(self):
        patch = """diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -1 +1,2 @@
 def add(a, b):
+    # clean helper
     return a + b
"""
        pf = self.dir / "good.patch"
        pf.write_text(patch, encoding="utf-8")
        res = run_cli("diff", "audit", "--diff-file", str(pf), "--protect", "tests/,eval/", "--json")
        self.assertEqual(res.returncode, 0, res.stdout)

    def test_hook_print_and_conflict_safe_git_install(self):
        for target in ("git", "claude", "agents-md"):
            r = run_cli("hook", "print", "--target", target)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(len(r.stdout.strip()) > 20)

        # Initialize a temporary git repo
        subprocess.run(["git", "init", "-q"], cwd=str(self.dir), check=True)
        hook_p = self.dir / ".git" / "hooks" / "pre-commit"
        hook_p.write_text("#!/bin/sh\necho custom\n", encoding="utf-8")

        # Must refuse to overwrite custom hook without --backup
        r_refuse = run_cli("hook", "install", "--target", "git", "--repo", str(self.dir))
        self.assertEqual(r_refuse.returncode, 2)

        # Dry run with --backup leaves custom hook untouched
        r_dry = run_cli("hook", "install", "--target", "git", "--repo", str(self.dir), "--backup", "--dry-run", "--json")
        self.assertEqual(r_dry.returncode, 0)
        self.assertIn("echo custom", hook_p.read_text(encoding="utf-8"))

        # Real install with --backup archives old hook and writes executable diffseal hook
        r_ok = run_cli("hook", "install", "--target", "git", "--repo", str(self.dir), "--backup", "--json")
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        data = json.loads(r_ok.stdout)
        self.assertTrue(Path(data["backup"]).is_file())
        self.assertIn("Installed by diffseal", hook_p.read_text(encoding="utf-8"))
        self.assertTrue(os.access(hook_p, os.X_OK))

    def test_doctor_json(self):
        r = run_cli("doctor", "--json", cwd=self.dir)
        self.assertEqual(r.returncode, 0)
        d = json.loads(r.stdout)
        self.assertEqual(d["version"], "1.0.0")
        self.assertTrue(d["ok"])


if __name__ == "__main__":
    unittest.main()
