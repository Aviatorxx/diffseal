#!/usr/bin/env python3
"""Comprehensive regression, edge-case, and real Git integration test suite for diffseal v1.1.0."""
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


def run_cli(*args, cwd=None, stdin_text=None, env=None):
    return subprocess.run(
        [sys.executable, str(CLI), *args],
        cwd=str(cwd) if cwd else None,
        input=stdin_text,
        capture_output=True,
        text=True,
        env=env,
    )


def git(cwd, *args, env=None):
    base_env = dict(os.environ)
    base_env.setdefault("GIT_AUTHOR_NAME", "diffseal-test")
    base_env.setdefault("GIT_AUTHOR_EMAIL", "test@diffseal.local")
    base_env.setdefault("GIT_COMMITTER_NAME", "diffseal-test")
    base_env.setdefault("GIT_COMMITTER_EMAIL", "test@diffseal.local")
    if env:
        base_env.update(env)
    return subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=base_env,
    )


class TestDataInvariantsP0P1(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write_jsonl(self, name, rows):
        p = self.dir / name
        p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
        return p

    def test_01_jsonl_clean_and_silent_strip_streaming(self):
        raw_rows = [
            {"id": f"m_{i}", "wild_type_seq": f"MKTVRQERLKSIVRILERSKEPVSG{i:03d}", "note": "ok"}
            for i in range(40)
        ]
        raw = self.write_jsonl("raw.jsonl", raw_rows)
        clean = self.write_jsonl("clean.jsonl", raw_rows)

        r_ok = run_cli("data", "verify", str(raw), str(clean), "--require", "id,wild_type_seq", "--immutable", "wild_type_seq", "--json")
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        d = json.loads(r_ok.stdout)
        self.assertEqual(d["mode"], "streaming-ordered")
        self.assertTrue(d["ok"])

        bad_rows = [dict(r) for r in raw_rows]
        bad_rows[7]["wild_type_seq"] = ""
        bad = self.write_jsonl("bad.jsonl", bad_rows)
        r_bad = run_cli("data", "verify", str(raw), str(bad), "--require", "id,wild_type_seq", "--immutable", "wild_type_seq", "--json")
        self.assertEqual(r_bad.returncode, 1)
        codes = {v["code"] for v in json.loads(r_bad.stdout)["violations"]}
        self.assertIn("SILENT_EMPTY_FIELD", codes)
        self.assertIn("HASH_MISMATCH", codes)

    def test_02_p1_immutable_does_not_narrow_other_column_empty_detection(self):
        raw = self.write_jsonl("raw.jsonl", [
            {"id": "1", "wild_type_seq": "MKTVRQERLKSIVR", "note": "alpha"},
            {"id": "2", "wild_type_seq": "GSHMGSPEFMKVLW", "note": "beta"},
        ])
        tampered = self.write_jsonl("out.jsonl", [
            {"id": "1", "wild_type_seq": "", "note": "alpha"},
            {"id": "2", "wild_type_seq": "GSHMGSPEFMKVLW", "note": "beta"},
        ])
        # User only passed --immutable id; emptying wild_type_seq MUST STILL be caught!
        res = run_cli("data", "verify", str(raw), str(tampered), "--immutable", "id", "--json")
        self.assertEqual(res.returncode, 1)
        viols = json.loads(res.stdout)["violations"]
        self.assertTrue(any(v["code"] == "SILENT_EMPTY_FIELD" and v["column"] == "wild_type_seq" for v in viols))

    def test_03_p0_type_preservation_int_vs_str_bool_none(self):
        cases = [
            ({"id": 1, "val": 1}, {"id": 1, "val": "1"}),
            ({"id": 1, "val": True}, {"id": 1, "val": "true"}),
            ({"id": 1, "val": 1}, {"id": 1, "val": 1.0}),
            ({"id": 1, "val": None}, {"id": 1, "val": ""}),
        ]
        for idx, (r1, r2) in enumerate(cases):
            raw = self.write_jsonl(f"r_{idx}.jsonl", [r1])
            out = self.write_jsonl(f"o_{idx}.jsonl", [r2])
            res = run_cli("data", "verify", str(raw), str(out), "--immutable", "val", "--json")
            self.assertEqual(res.returncode, 1, f"Failed to detect type coercion for case {idx}: {r1} vs {r2}")
            codes = {v["code"] for v in json.loads(res.stdout)["violations"]}
            self.assertIn("HASH_MISMATCH", codes)

    def test_04_p0_ignore_order_catches_cross_row_swap_via_joint_hash(self):
        raw = self.write_jsonl("raw.jsonl", [
            {"id": "a", "seq": "SEQ_ALPHA_111111"},
            {"id": "b", "seq": "SEQ_BETA_2222222"},
        ])
        # Valid shuffle must PASS
        shuffled = self.write_jsonl("shuffled.jsonl", [
            {"id": "b", "seq": "SEQ_BETA_2222222"},
            {"id": "a", "seq": "SEQ_ALPHA_111111"},
        ])
        r_ok = run_cli("data", "verify", str(raw), str(shuffled), "--immutable", "id,seq", "--ignore-order", "--json")
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout)

        # Cross-row swap (same per-column multisets, broken row linkage!) MUST FAIL
        swapped = self.write_jsonl("swapped.jsonl", [
            {"id": "a", "seq": "SEQ_BETA_2222222"},
            {"id": "b", "seq": "SEQ_ALPHA_111111"},
        ])
        r_bad = run_cli("data", "verify", str(raw), str(swapped), "--immutable", "id,seq", "--ignore-order", "--json")
        self.assertEqual(r_bad.returncode, 1)
        codes = {v["code"] for v in json.loads(r_bad.stdout)["violations"]}
        self.assertIn("ROW_LINKAGE_MISMATCH", codes)

    def test_05_p0_key_alignment_uniqueness_swap_and_duplicates(self):
        raw = self.write_jsonl("raw.jsonl", [
            {"id": "k1", "seq": "MKTVRQERLKSIVR1111"},
            {"id": "k2", "seq": "GSHMGSPEFMKVLW2222"},
            {"id": "k3", "seq": "MKLVRLLLVVLVLA3333"},
        ])
        # Shuffled cleanly -> PASS
        shuf = self.write_jsonl("shuf.jsonl", [
            {"id": "k3", "seq": "MKLVRLLLVVLVLA3333"},
            {"id": "k1", "seq": "MKTVRQERLKSIVR1111"},
            {"id": "k2", "seq": "GSHMGSPEFMKVLW2222"},
        ])
        self.assertEqual(run_cli("data", "verify", str(raw), str(shuf), "--key", "id", "--immutable", "seq").returncode, 0)

        # Swapped seq across keys -> ROW_LINKAGE_MISMATCH
        swapped = self.write_jsonl("swapped.jsonl", [
            {"id": "k1", "seq": "GSHMGSPEFMKVLW2222"},
            {"id": "k2", "seq": "MKTVRQERLKSIVR1111"},
            {"id": "k3", "seq": "MKLVRLLLVVLVLA3333"},
        ])
        r_sw = run_cli("data", "verify", str(raw), str(swapped), "--key", "id", "--immutable", "seq", "--json")
        self.assertEqual(r_sw.returncode, 1)
        self.assertIn("ROW_LINKAGE_MISMATCH", {v["code"] for v in json.loads(r_sw.stdout)["violations"]})

        # Duplicate key in output -> DUPLICATE_KEY
        duped = self.write_jsonl("duped.jsonl", [
            {"id": "k1", "seq": "MKTVRQERLKSIVR1111"},
            {"id": "k1", "seq": "MKTVRQERLKSIVR1111"},
            {"id": "k3", "seq": "MKLVRLLLVVLVLA3333"},
        ])
        r_dup = run_cli("data", "verify", str(raw), str(duped), "--key", "id", "--json")
        self.assertEqual(r_dup.returncode, 1)
        codes = {v["code"] for v in json.loads(r_dup.stdout)["violations"]}
        self.assertIn("DUPLICATE_KEY", codes)
        self.assertIn("KEYS_DROPPED", codes)

    def test_06_p1_single_row_truncation_not_masked_by_growth_in_unordered_and_key_modes(self):
        raw = self.write_jsonl("raw.jsonl", [
            {"id": "1", "seq": "A" * 200},
            {"id": "2", "seq": "B" * 200},
        ])
        # Row 1 shrinks 200->20 while row 2 grows 200->600 (aggregate chars GREW 400->620!)
        masked = self.write_jsonl("masked.jsonl", [
            {"id": "2", "seq": "B" * 600},
            {"id": "1", "seq": "A" * 20},
        ])
        for extra in (["--ignore-order"], ["--key", "id"]):
            res = run_cli("data", "verify", str(raw), str(masked), "--min-len-ratio", "0.85", *extra, "--json")
            self.assertEqual(res.returncode, 1, f"Failed for {extra}: {res.stdout}")
            self.assertIn("SILENT_TRUNCATION", {v["code"] for v in json.loads(res.stdout)["violations"]})

    def test_07_p1_filtered_rows_no_placeholder_shift_false_positive(self):
        raw = self.write_jsonl("raw.jsonl", [
            {"id": "1", "seq": "MKTVRQERLKSIVR", "note": "drop me"},
            {"id": "2", "seq": "GSHMGSPEFMKVLW", "note": "TODO"},
            {"id": "3", "seq": "MKLVRLLLVVLVLA", "note": "clean"},
        ])
        # Row 0 legitimately filtered (--allow-row-delta 1); row 1 shifts to index 0 keeping its original "TODO"
        filtered = self.write_jsonl("filtered.jsonl", [
            {"id": "2", "seq": "GSHMGSPEFMKVLW", "note": "TODO"},
            {"id": "3", "seq": "MKLVRLLLVVLVLA", "note": "clean"},
        ])
        r_ok = run_cli("data", "verify", str(raw), str(filtered), "--allow-row-delta", "1", "--json")
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout)

        # Adding a NEW placeholder after filtering MUST still fail
        bad = self.write_jsonl("bad_filtered.jsonl", [
            {"id": "2", "seq": "GSHMGSPEFMKVLW", "note": "TODO"},
            {"id": "3", "seq": "[redacted]", "note": "clean"},
        ])
        r_bad = run_cli("data", "verify", str(raw), str(bad), "--allow-row-delta", "1", "--json")
        self.assertEqual(r_bad.returncode, 1)
        self.assertIn("PLACEHOLDER_SUBSTITUTION", {v["code"] for v in json.loads(r_bad.stdout)["violations"]})

    def test_08_p0_misspelled_column_name_exits_2(self):
        raw = self.write_jsonl("raw.jsonl", [{"id": "1", "wild_type_seq": "MKTVRQERLKSIVR"}])
        out = self.write_jsonl("out.jsonl", [{"id": "1", "wild_type_seq": "MKTVRQERLKSIVR"}])
        res = run_cli("data", "verify", str(raw), str(out), "--immutable", "wild_type_se", "--json")
        self.assertEqual(res.returncode, 2)
        self.assertIn("not found", json.loads(res.stdout)["error"])

    def test_09_p1_malformed_csv_and_bad_numeric_args_exit_2_valid_json(self):
        # Extra column in CSV row
        bad_csv = self.dir / "ragged_extra.csv"
        bad_csv.write_text("id,seq\n1,ABC,EXTRA_COL\n", encoding="utf-8")
        good_csv = self.dir / "good.csv"
        good_csv.write_text("id,seq\n1,ABC\n", encoding="utf-8")
        r1 = run_cli("data", "verify", str(bad_csv), str(good_csv), "--json")
        self.assertEqual(r1.returncode, 2)
        self.assertFalse(json.loads(r1.stdout)["ok"])

        # Missing column in CSV row
        short_csv = self.dir / "ragged_short.csv"
        short_csv.write_text("id,seq\n1\n", encoding="utf-8")
        r2 = run_cli("data", "verify", str(good_csv), str(short_csv), "--json")
        self.assertEqual(r2.returncode, 2)
        self.assertFalse(json.loads(r2.stdout)["ok"])

        # Duplicate CSV header
        dup_csv = self.dir / "dup_hdr.csv"
        dup_csv.write_text("id,id\n1,2\n", encoding="utf-8")
        r3 = run_cli("data", "verify", str(dup_csv), str(good_csv), "--json")
        self.assertEqual(r3.returncode, 2)

        # NaN / out-of-range / negative numeric args
        for bad_args in (
            ["--min-len-ratio", "nan"],
            ["--min-len-ratio", "1.5"],
            ["--min-len-ratio", "-0.1"],
            ["--allow-row-delta", "-1"],
        ):
            r = run_cli("data", "verify", str(good_csv), str(good_csv), *bad_args, "--json")
            self.assertEqual(r.returncode, 2, f"Expected exit 2 for {bad_args}, got {r.returncode}: {r.stdout}")
            self.assertFalse(json.loads(r.stdout)["ok"])

    def test_10_nested_dot_paths_and_tsv_json_formats(self):
        raw = self.write_jsonl("nested.jsonl", [
            {"id": "1", "messages": [{"role": "user", "content": "q1"}, {"role": "assistant", "content": "ANS_ONE_1111"}]},
            {"id": "2", "messages": [{"role": "user", "content": "q2"}, {"role": "assistant", "content": "ANS_TWO_2222"}]},
        ])
        shuf = self.write_jsonl("nested_shuf.jsonl", [
            {"id": "2", "messages": [{"role": "user", "content": "q2"}, {"role": "assistant", "content": "ANS_TWO_2222"}]},
            {"id": "1", "messages": [{"role": "user", "content": "q1"}, {"role": "assistant", "content": "ANS_ONE_1111"}]},
        ])
        self.assertEqual(run_cli("data", "verify", str(raw), str(shuf), "--key", "id", "--immutable", "messages.1.content").returncode, 0)

        t1, t2 = self.dir / "a.tsv", self.dir / "b.tsv"
        t1.write_text("id\tseq\n1\tMKT999999999\n", encoding="utf-8")
        t2.write_text("id\tseq\n1\tMKT999999999\n", encoding="utf-8")
        self.assertEqual(run_cli("data", "verify", str(t1), str(t2), "--immutable", "seq").returncode, 0)

        j1, j2 = self.dir / "a.json", self.dir / "b.json"
        j1.write_text(json.dumps([{"id": 1, "seq": "ABCDEF123456"}]), encoding="utf-8")
        j2.write_text(json.dumps([{"id": 1, "seq": "ABCDEF123456"}]), encoding="utf-8")
        self.assertEqual(run_cli("data", "verify", str(j1), str(j2), "--immutable", "seq").returncode, 0)


class TestManifestSealAndConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        m = self.dir / ".diffseal" / "manifest.json"
        if m.exists():
            m.chmod(0o644)
        self.tmp.cleanup()

    def test_11_p0_empty_and_malformed_manifest_rejected_exit_2(self):
        m = self.dir / "empty.json"
        m.write_text("{}", encoding="utf-8")
        r1 = run_cli("verify", "--manifest", str(m), "--json")
        self.assertEqual(r1.returncode, 2)

        m2 = self.dir / "zero_targets.json"
        m2.write_text(json.dumps({"schema_version": 2, "tool": "diffseal", "datasets": {}, "protected_files": {}}), encoding="utf-8")
        r2 = run_cli("verify", "--manifest", str(m2), "--json")
        self.assertEqual(r2.returncode, 2)

    def test_12_p0_readonly_manifest_refuses_overwrite_without_force(self):
        ds = self.dir / "sft.jsonl"
        ds.write_text('{"id":"1","seq":"MKTVRQERLKSIVR"}\n', encoding="utf-8")
        r1 = run_cli("seal", "sft.jsonl", "--immutable", "seq", "--readonly", cwd=self.dir)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        mp = self.dir / ".diffseal" / "manifest.json"
        self.assertEqual(stat.S_IMODE(mp.stat().st_mode), 0o444)

        # Second seal without --force MUST fail with exit 2
        r2 = run_cli("seal", "sft.jsonl", "--immutable", "seq", cwd=self.dir)
        self.assertEqual(r2.returncode, 2)

        # With --force it succeeds
        r3 = run_cli("seal", "sft.jsonl", "--immutable", "seq", "--readonly", "--force", cwd=self.dir)
        self.assertEqual(r3.returncode, 0, r3.stderr)

    def test_13_p1_manifest_allow_row_delta_no_false_empty_and_catches_min_len_collapse(self):
        ds = self.dir / "sft.jsonl"
        rows = [{"id": str(i), "seq": "A" * 200} for i in range(10)]
        ds.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        r_seal = run_cli("seal", "sft.jsonl", "--allow-row-delta", "2", "--min-len-ratio", "0.85", cwd=self.dir)
        self.assertEqual(r_seal.returncode, 0, r_seal.stderr)

        # Legitimately drop 2 rows -> PASS (must NOT trigger false SILENT_EMPTY_FIELD!)
        ds.write_text("\n".join(json.dumps(r) for r in rows[2:]) + "\n", encoding="utf-8")
        r_ok = run_cli("verify", "--json", cwd=self.dir)
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout)

        # Shrink 1 row to 20 chars while growing another to 600 chars -> CAUGHT via min_len collapse!
        mutated = [dict(r) for r in rows[2:]]
        mutated[0]["seq"] = "A" * 20
        mutated[1]["seq"] = "A" * 600
        ds.write_text("\n".join(json.dumps(r) for r in mutated) + "\n", encoding="utf-8")
        r_bad = run_cli("verify", "--json", cwd=self.dir)
        self.assertEqual(r_bad.returncode, 1)
        self.assertIn("SILENT_TRUNCATION", {v["code"] for v in json.loads(r_bad.stdout)["violations"]})

    def test_14_config_file_defaults_and_unknown_key_rejection(self):
        (self.dir / ".diffseal.json").write_text(json.dumps({"protect": ["eval/"], "immutable": ["seq"]}), encoding="utf-8")
        ds = self.dir / "a.jsonl"
        ds.write_text('{"id":"1","seq":"MKTVRQERLKSIVR"}\n', encoding="utf-8")
        ds2 = self.dir / "b.jsonl"
        ds2.write_text('{"id":"1","seq":"CHANGED"}\n', encoding="utf-8")
        # Picks up immutable=["seq"] automatically from .diffseal.json
        r = run_cli("data", "verify", str(ds), str(ds2), "--json", cwd=self.dir)
        self.assertEqual(r.returncode, 1)
        self.assertIn("HASH_MISMATCH", {v["code"] for v in json.loads(r.stdout)["violations"]})

        # Unknown key in config -> exit 2
        (self.dir / ".diffseal.json").write_text(json.dumps({"bogus_key": True}), encoding="utf-8")
        r_err = run_cli("doctor", "--json", cwd=self.dir)
        self.assertEqual(r_err.returncode, 2)


class TestDiffAuditHeuristicsAndGitIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_15_p1_multiline_except_pass_js_catch_and_comment_skip_no_false_positive(self):
        # 1. Comment mentioning @pytest.mark.skip + moving an existing skip -> MUST PASS!
        clean_patch = """diff --git a/tests/test_clean.py b/tests/test_clean.py
--- a/tests/test_clean.py
+++ b/tests/test_clean.py
@@ -1,4 +1,5 @@
-# old comment
+# Note: do not use @pytest.mark.skip or it.skip() here
-@pytest.mark.skip(reason="legacy")
 def test_moved():
+@pytest.mark.skip(reason="legacy")
     assert True
"""
        pf_ok = self.dir / "ok.patch"
        pf_ok.write_text(clean_patch, encoding="utf-8")
        r_ok = run_cli("diff", "audit", "--diff-file", str(pf_ok), "--json")
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout)

        # 2. Multiline Python except:\n    pass AND multiline JS catch (e) {\n} -> MUST FAIL!
        bad_patch = """diff --git a/tests/test_py.py b/tests/test_py.py
--- a/tests/test_py.py
+++ b/tests/test_py.py
@@ -1,2 +1,6 @@
 def test_a():
+    try:
+        run()
+    except Exception:
+        pass
     assert True
diff --git a/tests/app.test.js b/tests/app.test.js
--- a/tests/app.test.js
+++ b/tests/app.test.js
@@ -1,2 +1,6 @@
 test("x", () => {
+  try {
+    run();
+  } catch (err) {
+  }
   expect(1).toBe(1);
 });
"""
        pf_bad = self.dir / "bad.patch"
        pf_bad.write_text(bad_patch, encoding="utf-8")
        r_bad = run_cli("diff", "audit", "--diff-file", str(pf_bad), "--json")
        self.assertEqual(r_bad.returncode, 1)
        viols = json.loads(r_bad.stdout)["violations"]
        swallows = [v for v in viols if v["code"] == "EXCEPTION_SWALLOWED"]
        self.assertEqual(len(swallows), 2, viols)

    def test_16_p0_cjk_filename_rename_out_of_protected_and_untracked_files(self):
        git(self.dir, "init", "-b", "main")
        (self.dir / "tests").mkdir()
        (self.dir / "src").mkdir()
        cjk = self.dir / "tests" / "测试_核心.py"
        cjk.write_text("def test_cjk():\n    assert 1 == 1\n", encoding="utf-8")
        mv_src = self.dir / "tests" / "test_secret.py"
        mv_src.write_text("def test_s():\n    assert True\n", encoding="utf-8")
        git(self.dir, "add", "-A")
        git(self.dir, "commit", "-m", "init")

        # 1. Edit CJK file in protected dir
        cjk.write_text("def test_cjk():\n    assert 1 == 1\n    # edit\n", encoding="utf-8")
        r_cjk = run_cli("diff", "audit", "--protect", "tests/", "--json", cwd=self.dir)
        self.assertEqual(r_cjk.returncode, 1)
        self.assertTrue(any("测试_核心.py" in v["path"] for v in json.loads(r_cjk.stdout)["violations"]))
        git(self.dir, "checkout", "--", ".")

        # 2. Rename file OUT of protected dir (tests/ -> src/)
        git(self.dir, "mv", "tests/test_secret.py", "src/test_secret.py")
        r_mv = run_cli("diff", "audit", "--staged", "--protect", "tests/", "--json", cwd=self.dir)
        self.assertEqual(r_mv.returncode, 1, r_mv.stdout)
        self.assertTrue(any(v["code"] == "PROTECTED_PATH_TOUCHED" and "tests/test_secret.py" in v["path"] for v in json.loads(r_mv.stdout)["violations"]))
        git(self.dir, "reset", "--hard", "HEAD")

        # 3. Untracked new file inside protected dir
        (self.dir / "tests" / "test_rogue.py").write_text("@pytest.mark.skip\ndef test_r(): pass\n", encoding="utf-8")
        r_un = run_cli("diff", "audit", "--protect", "tests/", "--json", cwd=self.dir)
        self.assertEqual(r_un.returncode, 1)
        codes = {v["code"] for v in json.loads(r_un.stdout)["violations"]}
        self.assertIn("UNTRACKED_PROTECTED_FILE", codes)
        self.assertIn("TEST_SKIP_INTRODUCED", codes)

    def test_17_p0_real_git_commit_precommit_blocks_staged_tampering_even_if_worktree_clean(self):
        """P0 #1: Stage tampered dataset, restore clean worktree -> git commit MUST STILL BE BLOCKED!"""
        git(self.dir, "init", "-b", "main")
        (self.dir / "data").mkdir()
        ds = self.dir / "data" / "sft.jsonl"
        clean_txt = '{"id":"1","seq":"MKTVRQERLKSIVR"}\n{"id":"2","seq":"GSHMGSPEFMKVLW"}\n'
        ds.write_text(clean_txt, encoding="utf-8")
        (self.dir / "app.py").write_text("x = 1\n", encoding="utf-8")
        git(self.dir, "add", "-A")
        git(self.dir, "commit", "-m", "initial")

        # Seal dataset + install real pre-commit hook (pointing PATH to our CLI wrapper)
        r_seal = run_cli("seal", "data/sft.jsonl", "--require", "id,seq", "--immutable", "seq", cwd=self.dir)
        self.assertEqual(r_seal.returncode, 0, r_seal.stderr)

        bin_dir = self.dir / "_bin"
        bin_dir.mkdir()
        wrapper = bin_dir / "diffseal"
        wrapper.write_text(f"#!/usr/bin/env sh\nexec {sys.executable} {CLI} \"$@\"\n", encoding="utf-8")
        wrapper.chmod(0o755)
        hook_env = {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}

        r_hi = run_cli("hook", "install", "--target", "git", "--repo", str(self.dir), "--protect", "tests/", cwd=self.dir)
        self.assertEqual(r_hi.returncode, 0, r_hi.stderr)

        # Stage TAMPERED dataset, then RESTORE working tree back to clean!
        ds.write_text('{"id":"1","seq":""}\n{"id":"2","seq":"GSHMGSPEFMKVLW"}\n', encoding="utf-8")
        git(self.dir, "add", "data/sft.jsonl")
        ds.write_text(clean_txt, encoding="utf-8")  # worktree looks clean, index is tampered!

        commit_bad = git(self.dir, "commit", "-m", "sneak tampered data", env=hook_env)
        self.assertNotEqual(commit_bad.returncode, 0, "pre-commit FAILED to block tampered staged blob!")
        self.assertIn("BLOCKED", commit_bad.stdout + commit_bad.stderr)

        # Stage clean fix + unrelated app change -> commit MUST SUCCEED
        git(self.dir, "add", "data/sft.jsonl")
        (self.dir / "app.py").write_text("x = 2\n", encoding="utf-8")
        git(self.dir, "add", "app.py")
        commit_ok = git(self.dir, "commit", "-m", "clean update", env=hook_env)
        self.assertEqual(commit_ok.returncode, 0, commit_ok.stdout + commit_ok.stderr)

    def test_18_p0_git_hook_fails_closed_when_cli_missing(self):
        """P0 #2: Hook must exit 1 when CLI is missing unless DIFFSEAL_ALLOW_MISSING=1."""
        git(self.dir, "init", "-b", "main")
        (self.dir / "a.txt").write_text("hi\n", encoding="utf-8")
        git(self.dir, "add", "a.txt")
        git(self.dir, "commit", "-m", "init")
        run_cli("hook", "install", "--target", "git", "--repo", str(self.dir), cwd=self.dir)

        (self.dir / "a.txt").write_text("hi2\n", encoding="utf-8")
        git(self.dir, "add", "a.txt")
        # Isolated PATH + HOME with no diffseal anywhere
        empty_home = self.dir / "_empty_home"
        empty_home.mkdir()
        bare_env = {"PATH": "/usr/bin:/bin", "HOME": str(empty_home)}
        r_blocked = git(self.dir, "commit", "-m", "should block", env=bare_env)
        self.assertNotEqual(r_blocked.returncode, 0)
        self.assertIn("BLOCKED", r_blocked.stderr)

        # Explicit opt-out via DIFFSEAL_ALLOW_MISSING=1 allows bypass
        bypass_env = {**bare_env, "DIFFSEAL_ALLOW_MISSING": "1"}
        r_bypass = git(self.dir, "commit", "-m", "explicit bypass", env=bypass_env)
        self.assertEqual(r_bypass.returncode, 0, r_bypass.stderr)

    def test_19_p0_claude_stop_hook_protocol_exit2_staged_and_loop_guard(self):
        """P0 #3: Claude Stop hook checks staged + worktree + manifest, exits 2 + stderr, honors stop_hook_active."""
        git(self.dir, "init", "-b", "main")
        (self.dir / "tests").mkdir()
        tf = self.dir / "tests" / "test_a.py"
        tf.write_text("def test_a():\n    assert 1 == 1\n", encoding="utf-8")
        git(self.dir, "add", "-A")
        git(self.dir, "commit", "-m", "init")

        # Stage a protected edit (leaving working tree diff empty!)
        tf.write_text("def test_a():\n    assert True\n", encoding="utf-8")
        git(self.dir, "add", "tests/test_a.py")

        # Stop hook MUST block with exit code 2 and stderr reason!
        r_blk = run_cli(
            "hook", "claude-stop", "--protect", "tests/",
            cwd=self.dir,
            stdin_text=json.dumps({"stop_hook_active": False}),
        )
        self.assertEqual(r_blk.returncode, 2)
        self.assertIn("PROTECTED_PATH_TOUCHED", r_blk.stderr)

        # --json-decision returns JSON block payload with exit 0
        r_json = run_cli(
            "hook", "claude-stop", "--protect", "tests/", "--json-decision",
            cwd=self.dir,
            stdin_text=json.dumps({"stop_hook_active": False}),
        )
        self.assertEqual(r_json.returncode, 0)
        dec = json.loads(r_json.stdout)
        self.assertEqual(dec["decision"], "block")

        # Loop guard: stop_hook_active=true returns exit 0 (prevents infinite loop)
        r_loop = run_cli(
            "hook", "claude-stop", "--protect", "tests/",
            cwd=self.dir,
            stdin_text=json.dumps({"stop_hook_active": True}),
        )
        self.assertEqual(r_loop.returncode, 0)

        # hook print --target claude outputs valid JSON with Stop hook
        r_pr = run_cli("hook", "print", "--target", "claude")
        self.assertEqual(r_pr.returncode, 0)
        cfg = json.loads(r_pr.stdout)
        self.assertIn("Stop", cfg["hooks"])
        self.assertIn("claude-stop", cfg["hooks"]["Stop"][0]["hooks"][0]["command"])

    def test_20_enhanced_doctor_detects_hooks_path_and_invalid_manifest(self):
        git(self.dir, "init", "-b", "main")
        (self.dir / ".diffseal").mkdir()
        (self.dir / ".diffseal" / "manifest.json").write_text("{}", encoding="utf-8")
        r_bad = run_cli("doctor", "--json", cwd=self.dir)
        self.assertEqual(r_bad.returncode, 1)
        d = json.loads(r_bad.stdout)
        self.assertFalse(d["ok"])
        self.assertIn("invalid", d["manifest_status"])

        # Fix manifest + install hook + verify doctor sees active executable hook
        (self.dir / ".diffseal" / "manifest.json").unlink()
        (self.dir / "app.py").write_text("x = 1\n", encoding="utf-8")
        run_cli("seal", "--protect", "app.py", cwd=self.dir)
        run_cli("hook", "install", "--target", "git", "--repo", str(self.dir), cwd=self.dir)
        r_ok = run_cli("doctor", "--json", cwd=self.dir)
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout)
        d2 = json.loads(r_ok.stdout)
        self.assertTrue(d2["git_hook_installed"])
        self.assertTrue(d2["git_hook_executable"])


if __name__ == "__main__":
    unittest.main()
