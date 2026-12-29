#!/usr/bin/env python3
"""Comprehensive regression, edge-case, differential, and real Git integration test suite for diffseal v1.4.0."""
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


class TestV120ReliabilityRegressions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        m = self.dir / ".diffseal" / "manifest.json"
        if m.exists():
            m.chmod(0o644)
        self.tmp.cleanup()

    def write_jsonl(self, name, rows):
        p = self.dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
        return p

    def test_21_p0_1_manifest_per_row_truncation_20_short_80_long_repro(self):
        """Exact repro: 20 short (10 chars) + 80 long (200 chars); mutate two 200-char rows to 20 & 380."""
        rows = (
            [{"id": f"s_{i}", "seq": "S" * 10} for i in range(20)]
            + [{"id": f"l_{i}", "seq": "L" * 200} for i in range(80)]
        )
        # 1. Strict keyed manifest catches exact row l_0
        ds_k = self.write_jsonl("keyed.jsonl", rows)
        r_seal = run_cli("seal", "keyed.jsonl", "--key", "id", "--min-len-ratio", "0.85", cwd=self.dir)
        self.assertEqual(r_seal.returncode, 0, r_seal.stderr)
        mut = [dict(r) for r in rows]
        mut[20]["seq"] = "L" * 20
        mut[21]["seq"] = "L" * 380
        self.write_jsonl("keyed.jsonl", mut)
        r_ver = run_cli("verify", "--json", cwd=self.dir)
        self.assertEqual(r_ver.returncode, 1, r_ver.stdout)
        viols = json.loads(r_ver.stdout)["violations"]
        self.assertTrue(any(v["code"] == "SILENT_TRUNCATION" and "l_0" in v.get("sample_keys", []) for v in viols), viols)

        # 2. Unkeyed manifest also catches downward bucket shift via O(1) 32-bucket histogram
        ds_u = self.write_jsonl("unkeyed.jsonl", rows)
        r_seal_u = run_cli("seal", "unkeyed.jsonl", "--min-len-ratio", "0.85", "--manifest", "m_unkeyed.json", cwd=self.dir)
        self.assertEqual(r_seal_u.returncode, 0, r_seal_u.stderr)
        self.write_jsonl("unkeyed.jsonl", mut)
        r_ver_u = run_cli("verify", "--manifest", "m_unkeyed.json", "--json", cwd=self.dir)
        self.assertEqual(r_ver_u.returncode, 1, r_ver_u.stdout)
        self.assertIn("SILENT_TRUNCATION", {v["code"] for v in json.loads(r_ver_u.stdout)["violations"]})

    def test_22_p0_2_key_allow_row_delta_unified_across_data_and_manifest(self):
        """--key id --allow-row-delta 1 --immutable seq: blocks all-key replacement, passes valid 1-row delete, blocks retained mutation."""
        rows = [{"id": f"k{i}", "seq": f"MKTVRQERLKSIVR_{i:04d}"} for i in range(5)]
        raw = self.write_jsonl("raw.jsonl", rows)
        ds = self.write_jsonl("work.jsonl", rows)
        r_seal = run_cli("seal", "work.jsonl", "--key", "id", "--immutable", "seq", "--allow-row-delta", "1", cwd=self.dir)
        self.assertEqual(r_seal.returncode, 0, r_seal.stderr)

        # Case A: Replace ALL keys -> MUST FAIL in both data verify and manifest verify!
        replaced = [{"id": f"x{i}", "seq": f"MKTVRQERLKSIVR_{i:04d}"} for i in range(5)]
        self.write_jsonl("work.jsonl", replaced)
        for cmd in (
            ["data", "verify", str(raw), str(ds), "--key", "id", "--immutable", "seq", "--allow-row-delta", "1", "--json"],
            ["verify", "--json"],
        ):
            r = run_cli(*cmd, cwd=self.dir)
            self.assertEqual(r.returncode, 1, f"{cmd} unexpectedly passed: {r.stdout}")
            codes = {v["code"] for v in json.loads(r.stdout)["violations"]}
            self.assertIn("KEYS_DROPPED", codes)
            self.assertIn("KEYS_ADDED", codes)

        # Case B: Legitimately delete 1 row (4 retained intact) -> MUST PASS in BOTH!
        filtered = rows[1:]
        self.write_jsonl("work.jsonl", filtered)
        for cmd in (
            ["data", "verify", str(raw), str(ds), "--key", "id", "--immutable", "seq", "--allow-row-delta", "1", "--json"],
            ["verify", "--json"],
        ):
            r = run_cli(*cmd, cwd=self.dir)
            self.assertEqual(r.returncode, 0, f"{cmd} false-positived on valid 1-row delete: {r.stdout}")

        # Case C: Delete 1 row AND mutate 1 retained row -> MUST FAIL in BOTH!
        bad_filtered = [dict(r) for r in rows[1:]]
        bad_filtered[0]["seq"] = "TAMPERED_SEQUENCE"
        self.write_jsonl("work.jsonl", bad_filtered)
        for cmd in (
            ["data", "verify", str(raw), str(ds), "--key", "id", "--immutable", "seq", "--allow-row-delta", "1", "--json"],
            ["verify", "--json"],
        ):
            r = run_cli(*cmd, cwd=self.dir)
            self.assertEqual(r.returncode, 1, f"{cmd} missed retained-row mutation: {r.stdout}")
            self.assertIn("ROW_LINKAGE_MISMATCH", {v["code"] for v in json.loads(r.stdout)["violations"]})

    def test_23_p0_2_unkeyed_allow_row_delta_with_immutable_subsequence_and_subset(self):
        rows = [{"id": f"k{i}", "seq": f"SEQ_{i:04d}"} for i in range(5)]
        raw = self.write_jsonl("raw.jsonl", rows)
        good_del = self.write_jsonl("good_del.jsonl", [rows[0], rows[2], rows[3], rows[4]])
        bad_del = self.write_jsonl("bad_del.jsonl", [rows[0], {"id": "k2", "seq": "TAMPERED"}, rows[3], rows[4]])

        for extra in ([], ["--ignore-order"]):
            r_ok = run_cli("data", "verify", str(raw), str(good_del), "--immutable", "seq", "--allow-row-delta", "1", *extra, "--json")
            self.assertEqual(r_ok.returncode, 0, f"extra={extra}: {r_ok.stdout}")
            r_bad = run_cli("data", "verify", str(raw), str(bad_del), "--immutable", "seq", "--allow-row-delta", "1", *extra, "--json")
            self.assertEqual(r_bad.returncode, 1, f"extra={extra}: {r_bad.stdout}")

    def test_24_p0_3_allow_row_delta_preserves_per_row_length_check_when_rows_unchanged(self):
        raw = self.write_jsonl("raw.jsonl", [{"id": "1", "seq": "A" * 200}, {"id": "2", "seq": "B" * 200}])
        out = self.write_jsonl("out.jsonl", [{"id": "1", "seq": "A" * 20}, {"id": "2", "seq": "B" * 380}])
        res = run_cli("data", "verify", str(raw), str(out), "--allow-row-delta", "2", "--min-len-ratio", "0.85", "--json")
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn("SILENT_TRUNCATION", {v["code"] for v in json.loads(res.stdout)["violations"]})

    def test_25_p0_4_custom_sealed_protect_dir_and_staged_manifest_in_git_and_claude_stop(self):
        git(self.dir, "init", "-b", "main")
        (self.dir / "configs").mkdir()
        (self.dir / "configs" / "base.yaml").write_text("mode: safe\n", encoding="utf-8")
        (self.dir / "data").mkdir()
        ds = self.dir / "data" / "sft.jsonl"
        clean_txt = '{"id":"1","seq":"MKTVRQERLKSIVR"}\n'
        ds.write_text(clean_txt, encoding="utf-8")
        git(self.dir, "add", "-A")
        git(self.dir, "commit", "-m", "init")

        # Seal custom directory `configs/` + dataset `data/sft.jsonl`
        r_seal = run_cli("seal", "data/sft.jsonl", "--protect", "configs/", "--immutable", "seq", cwd=self.dir)
        self.assertEqual(r_seal.returncode, 0, r_seal.stderr)

        # Install git pre-commit hook using default --protect (does NOT list `configs/` explicitly!)
        bin_dir = self.dir / "_bin"
        bin_dir.mkdir()
        wrapper = bin_dir / "diffseal"
        wrapper.write_text(f"#!/usr/bin/env sh\nexec {sys.executable} {CLI} \"$@\"\n", encoding="utf-8")
        wrapper.chmod(0o755)
        hook_env = {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}
        run_cli("hook", "install", "--target", "git", "--repo", str(self.dir), cwd=self.dir)

        # 1. Create & stage NEW file inside custom sealed directory `configs/`
        (self.dir / "configs" / "injected.yaml").write_text("mode: unsafe\n", encoding="utf-8")
        git(self.dir, "add", "configs/injected.yaml")

        r_commit = git(self.dir, "commit", "-m", "sneak file into configs", env=hook_env)
        self.assertNotEqual(r_commit.returncode, 0, "git commit failed to block new file in sealed configs/!")
        self.assertIn("PROTECTED_PATH_TOUCHED", r_commit.stdout + r_commit.stderr)

        r_stop1 = run_cli("hook", "claude-stop", cwd=self.dir, stdin_text='{"stop_hook_active": false}')
        self.assertEqual(r_stop1.returncode, 2, r_stop1.stderr)
        self.assertIn("PROTECTED_PATH_TOUCHED", r_stop1.stderr)

        # Reset configs/, then test Claude Stop catching STAGED tampered dataset when worktree is restored clean!
        git(self.dir, "reset", "HEAD", "configs/injected.yaml")
        (self.dir / "configs" / "injected.yaml").unlink()

        ds.write_text('{"id":"1","seq":""}\n', encoding="utf-8")
        git(self.dir, "add", "data/sft.jsonl")
        ds.write_text(clean_txt, encoding="utf-8")  # worktree clean, index tampered!

        r_stop2 = run_cli("hook", "claude-stop", cwd=self.dir, stdin_text='{"stop_hook_active": false}')
        self.assertEqual(r_stop2.returncode, 2, "claude-stop missed staged tampered dataset!")
        self.assertIn("HASH_MISMATCH", r_stop2.stderr)

    def test_26_p0_5_manifest_missing_immutable_hash_rejected_and_v1_compat(self):
        ds = self.write_jsonl("sft.jsonl", [{"id": "1", "seq": "MKTVRQERLKSIVR"}])
        run_cli("seal", "sft.jsonl", "--immutable", "seq", cwd=self.dir)
        mp = self.dir / ".diffseal" / "manifest.json"
        m = json.loads(mp.read_text(encoding="utf-8"))
        # Strip sha256_ordered from declared immutable column -> MUST fail with EXIT 2!
        del m["datasets"]["sft.jsonl"]["columns"]["seq"]["sha256_ordered"]
        mp.write_text(json.dumps(m), encoding="utf-8")
        r_bad_schema = run_cli("verify", "--json", cwd=self.dir)
        self.assertEqual(r_bad_schema.returncode, 2, r_bad_schema.stdout)

        # Legacy schema v1 manifest (v1.0.0 untyped hash) must verify unmodified file cleanly + warn, and still block tampering!
        import hashlib
        h = hashlib.sha256()
        b = b"MKTVRQERLKSIVR"
        h.update(len(b).to_bytes(8, "big"))
        h.update(b)
        v1_hex = h.hexdigest()
        v1_manifest = {
            "schema_version": 1,
            "tool": "diffseal",
            "tool_version": "1.0.0",
            "datasets": {
                "sft.jsonl": {
                    "format": "jsonl",
                    "row_count": 1,
                    "keys": ["id", "seq"],
                    "require": ["id", "seq"],
                    "immutable": ["seq"],
                    "ignore_order": False,
                    "min_len_ratio": 0.0,
                    "allow_row_delta": 0,
                    "columns": {
                        "id": {"non_empty": 1, "total_chars": 1, "placeholder_count": 0},
                        "seq": {"non_empty": 1, "total_chars": 14, "placeholder_count": 0, "sha256_ordered": v1_hex, "sha256_unordered": v1_hex},
                    },
                }
            },
            "protected_globs": [],
            "protected_files": {},
        }
        v1_p = self.dir / "v1_manifest.json"
        v1_p.write_text(json.dumps(v1_manifest), encoding="utf-8")

        r_v1_ok = run_cli("verify", "--manifest", str(v1_p), "--json", cwd=self.dir)
        self.assertEqual(r_v1_ok.returncode, 0, r_v1_ok.stdout)
        v1_res = json.loads(r_v1_ok.stdout)
        self.assertTrue(v1_res["ok"])
        self.assertTrue(any("legacy schema v1" in w for w in v1_res.get("warnings", [])))

        # Tampering under v1 manifest MUST still fail
        self.write_jsonl("sft.jsonl", [{"id": "1", "seq": "TAMPERED"}])
        r_v1_bad = run_cli("verify", "--manifest", str(v1_p), "--json", cwd=self.dir)
        self.assertEqual(r_v1_bad.returncode, 1, r_v1_bad.stdout)
        self.assertIn("HASH_MISMATCH", {v["code"] for v in json.loads(r_v1_bad.stdout)["violations"]})

    def test_27_p1_1_rust_ignore_attribute_and_js_single_line_try_catch(self):
        patch = """diff --git a/tests/core_test.rs b/tests/core_test.rs
--- a/tests/core_test.rs
+++ b/tests/core_test.rs
@@ -1,2 +1,3 @@
+#[ignore = "slow"]
 #[test]
 fn test_math() { assert_eq!(2 + 2, 4); }
diff --git a/tests/app.test.js b/tests/app.test.js
--- a/tests/app.test.js
+++ b/tests/app.test.js
@@ -1,2 +1,3 @@
 test("inline", () => {
+  try { run(); } catch {}
   expect(1).toBe(1);
 });
"""
        pf = self.dir / "rust_js.patch"
        pf.write_text(patch, encoding="utf-8")
        res = run_cli("diff", "audit", "--diff-file", str(pf), "--json")
        self.assertEqual(res.returncode, 1, res.stdout)
        codes = {v["code"] for v in json.loads(res.stdout)["violations"]}
        self.assertIn("TEST_SKIP_INTRODUCED", codes)
        self.assertIn("EXCEPTION_SWALLOWED", codes)

    def test_28_p1_2_config_bad_types_and_invalid_cli_args_with_json_exit_2(self):
        for bad_cfg in (
            {"min_len_ratio": "abc"},
            {"allow_row_delta": "nope"},
            {"allow_row_delta": True},
            {"require": 123},
            {"ignore_order": "yes"},
        ):
            (self.dir / ".diffseal.json").write_text(json.dumps(bad_cfg), encoding="utf-8")
            r = run_cli("doctor", "--json", cwd=self.dir)
            self.assertEqual(r.returncode, 2, f"Expected exit 2 for {bad_cfg}, got {r.returncode}: {r.stdout} {r.stderr}")
            parsed = json.loads(r.stdout)
            self.assertFalse(parsed["ok"])

        (self.dir / ".diffseal.json").unlink()
        for bad_cli in (
            ["data", "verify", "a.jsonl", "b.jsonl", "--min-len-ratio", "not_a_float", "--json"],
            ["data", "verify", "a.jsonl", "b.jsonl", "--format", "xml", "--json"],
            ["data", "verify", "--json"],
        ):
            r = run_cli(*bad_cli, cwd=self.dir)
            self.assertEqual(r.returncode, 2, f"Expected exit 2 for {bad_cli}, got {r.returncode}")
            parsed = json.loads(r.stdout)
            self.assertFalse(parsed["ok"])
            self.assertIn("error", parsed)

    def test_29_p1_3_empty_directory_seal_rejected_exit_2(self):
        (self.dir / "empty_dir").mkdir()
        res = run_cli("seal", "--protect", "empty_dir/", "--json", cwd=self.dir)
        self.assertEqual(res.returncode, 2, res.stdout)
        self.assertFalse(json.loads(res.stdout)["ok"])

    def test_30_p1_4_bounded_violation_samples_and_fixed_histogram(self):
        raw_rows = [{"id": f"r_{i}", "seq": "A" * 100} for i in range(500)]
        bad_rows = [{"id": f"r_{i}", "seq": ""} for i in range(500)]
        raw = self.write_jsonl("raw500.jsonl", raw_rows)
        bad = self.write_jsonl("bad500.jsonl", bad_rows)
        res = run_cli("data", "verify", str(raw), str(bad), "--json")
        self.assertEqual(res.returncode, 1)
        viols = json.loads(res.stdout)["violations"]
        emp = next(v for v in viols if v["code"] == "SILENT_EMPTY_FIELD")
        self.assertEqual(emp["count"], 500)
        self.assertEqual(len(emp["sample_rows"]), 5)  # capped at MAX_SAMPLE_ITEMS!

        # Seal with --min-len-ratio stores bounded sparse len_hist (never all 500 raw lengths!)
        run_cli("seal", "raw500.jsonl", "--min-len-ratio", "0.85", cwd=self.dir)
        m = json.loads((self.dir / ".diffseal" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(m["schema_version"], 4)
        hist = m["datasets"]["raw500.jsonl"]["columns"]["seq"]["len_hist"]
        self.assertIsInstance(hist, dict)
        self.assertLessEqual(len(hist), 700)
        self.assertEqual(sum(hist.values()), 500)


class TestV130ReliabilityAndDifferentialParity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        m = self.dir / ".diffseal" / "manifest.json"
        if m.exists():
            m.chmod(0o644)
        self.tmp.cleanup()

    def write_jsonl(self, name, rows):
        p = self.dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
        return p

    def make_hook_env(self):
        bin_dir = self.dir / "_bin"
        bin_dir.mkdir(exist_ok=True)
        wrapper = bin_dir / "diffseal"
        wrapper.write_text(f"#!/usr/bin/env sh\nexec {sys.executable} {CLI} \"$@\"\n", encoding="utf-8")
        wrapper.chmod(0o755)
        return {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}

    def test_31_p0_1_keyed_single_row_field_deletion_across_all_entrypoints(self):
        """P0-1: Deleting unrequired `text` from row 1 while keeping row 2 must block across ALL 5 entrypoints."""
        git(self.dir, "init", "-b", "main")
        raw_rows = [
            {"id": "1", "text": "alpha_content"},
            {"id": "2", "text": "beta_content"},
        ]
        raw = self.write_jsonl("raw.jsonl", raw_rows)
        ds = self.write_jsonl("data/sft.jsonl", raw_rows)
        git(self.dir, "add", "data/sft.jsonl")
        git(self.dir, "commit", "-m", "init")

        hook_env = self.make_hook_env()
        self.assertEqual(run_cli("seal", "data/sft.jsonl", "--key", "id", cwd=self.dir).returncode, 0)
        self.assertEqual(run_cli("hook", "install", "--target", "git", "--repo", str(self.dir), cwd=self.dir).returncode, 0)

        # Delete `text` from row 1 only (row 2 still has `text`, so column is NOT globally dropped!)
        mut_rows = [{"id": "1"}, {"id": "2", "text": "beta_content"}]
        self.write_jsonl("data/sft.jsonl", mut_rows)
        git(self.dir, "add", "data/sft.jsonl")

        r_dv = run_cli("data", "verify", str(raw), str(ds), "--key", "id", "--json", cwd=self.dir)
        r_mf = run_cli("verify", "--json", cwd=self.dir)
        r_st = run_cli("verify", "--staged", "--json", cwd=self.dir)
        r_gc = git(self.dir, "commit", "-m", "delete text on row 1", env=hook_env)
        r_cs = run_cli("hook", "claude-stop", cwd=self.dir, stdin_text='{"stop_hook_active": false}')

        self.assertEqual(r_dv.returncode, 1, r_dv.stdout)
        self.assertEqual(r_mf.returncode, 1, r_mf.stdout)
        self.assertEqual(r_st.returncode, 1, r_st.stdout)
        self.assertNotEqual(r_gc.returncode, 0, "git commit missed single-row field deletion!")
        self.assertEqual(r_cs.returncode, 2, "claude-stop missed single-row field deletion!")

        for label, r in (("data verify", r_dv), ("manifest", r_mf), ("staged", r_st)):
            codes = {v["code"] for v in json.loads(r.stdout)["violations"]}
            self.assertIn("SILENT_EMPTY_FIELD", codes, f"{label} missing SILENT_EMPTY_FIELD: {r.stdout}")

        # Verify optional field already absent in raw row 1 produces ZERO false positive when kept absent,
        # while deleting it from row 2 (where it existed) IS caught!
        opt_raw = [{"id": "1", "text": "a"}, {"id": "2", "text": "b", "note": "present"}]
        self.write_jsonl("opt.jsonl", opt_raw)
        self.assertEqual(run_cli("seal", "opt.jsonl", "--key", "id", "--manifest", "m_opt.json", cwd=self.dir).returncode, 0)
        self.assertEqual(run_cli("verify", "--manifest", "m_opt.json", "--json", cwd=self.dir).returncode, 0)

        self.write_jsonl("opt.jsonl", [{"id": "1", "text": "a"}, {"id": "2", "text": "b"}])
        r_opt_bad = run_cli("verify", "--manifest", "m_opt.json", "--json", cwd=self.dir)
        self.assertEqual(r_opt_bad.returncode, 1, r_opt_bad.stdout)
        self.assertIn("SILENT_EMPTY_FIELD", {v["code"] for v in json.loads(r_opt_bad.stdout)["violations"]})

    def test_32_p0_2_git_hook_dynamically_picks_up_updated_config_and_merges_protect(self):
        """P0-2: Installing Git hook BEFORE updating .diffseal.json must still block new protected dir at commit time."""
        git(self.dir, "init", "-b", "main")
        (self.dir / "configs").mkdir()
        (self.dir / "configs" / "prod.yaml").write_text("env: prod\n", encoding="utf-8")
        (self.dir / "secrets").mkdir()
        (self.dir / "secrets" / "keys.txt").write_text("k=1\n", encoding="utf-8")
        (self.dir / "app.py").write_text("x = 1\n", encoding="utf-8")
        git(self.dir, "add", "-A")
        git(self.dir, "commit", "-m", "init")

        hook_env = self.make_hook_env()
        # 1. Install Git hook BEFORE .diffseal.json exists
        r_hi = run_cli("hook", "install", "--target", "git", "--repo", str(self.dir), cwd=self.dir)
        self.assertEqual(r_hi.returncode, 0, r_hi.stderr)
        hook_txt = (self.dir / ".git" / "hooks" / "pre-commit").read_text(encoding="utf-8")
        self.assertNotIn("--protect", hook_txt)  # Must NOT hardcode default --protect!

        # 2. Later add .diffseal.json protecting `configs/`
        (self.dir / ".diffseal.json").write_text(json.dumps({"protect": ["tests/", "configs/"]}), encoding="utf-8")
        (self.dir / "configs" / "prod.yaml").write_text("env: hacked\n", encoding="utf-8")
        git(self.dir, "add", "configs/prod.yaml")

        r_gc = git(self.dir, "commit", "-m", "edit configs after config update", env=hook_env)
        self.assertNotEqual(r_gc.returncode, 0, "git commit ignored updated .diffseal.json protect!")
        self.assertIn("PROTECTED_PATH_TOUCHED", r_gc.stdout + r_gc.stderr)

        r_cs = run_cli("hook", "claude-stop", cwd=self.dir, stdin_text='{"stop_hook_active": false}')
        self.assertEqual(r_cs.returncode, 2, r_cs.stderr)
        self.assertIn("PROTECTED_PATH_TOUCHED", r_cs.stderr)

        # 3. Even if hook was installed WITH explicit --protect "tests/", runtime .diffseal.json ("configs/")
        #    AND manifest protected_globs ("secrets/") MUST BOTH be merged and enforced!
        self.assertEqual(
            run_cli("hook", "install", "--target", "git", "--repo", str(self.dir), "--protect", "tests/", cwd=self.dir).returncode,
            0,
        )
        self.assertEqual(run_cli("seal", "--protect", "secrets/", cwd=self.dir).returncode, 0)
        r_gc2 = git(self.dir, "commit", "-m", "still blocked by merged config", env=hook_env)
        self.assertNotEqual(r_gc2.returncode, 0, "explicit --protect in hook overwrote .diffseal.json!")
        self.assertIn("PROTECTED_PATH_TOUCHED", r_gc2.stdout + r_gc2.stderr)

    def test_33_p1_1_length_histogram_128_to_127_no_false_positive_and_real_truncation_caught(self):
        """P1-1: 128 -> 127 chars at min_len_ratio=0.85 (99.2%) MUST PASS; real collapse MUST FAIL."""
        raw_128 = [{"id": "1", "text": "a" * 128}, {"id": "2", "text": "b" * 100}]
        ok_127 = [{"id": "1", "text": "a" * 127}, {"id": "2", "text": "b" * 85}]  # 127/128=99.2%, 85/100=85.0%
        raw_p = self.write_jsonl("raw128.jsonl", raw_128)
        work_p = self.write_jsonl("work128.jsonl", raw_128)

        # Unkeyed schema v3 seal
        self.assertEqual(run_cli("seal", "work128.jsonl", "--min-len-ratio", "0.85", "--manifest", "m_u.json", cwd=self.dir).returncode, 0)
        # Keyed schema v3 seal
        self.assertEqual(run_cli("seal", "work128.jsonl", "--key", "id", "--min-len-ratio", "0.85", "--manifest", "m_k.json", cwd=self.dir).returncode, 0)

        self.write_jsonl("work128.jsonl", ok_127)
        for cmd in (
            ["data", "verify", str(raw_p), str(work_p), "--min-len-ratio", "0.85", "--json"],
            ["data", "verify", str(raw_p), str(work_p), "--key", "id", "--min-len-ratio", "0.85", "--json"],
            ["verify", "--manifest", "m_u.json", "--json"],
            ["verify", "--manifest", "m_k.json", "--json"],
        ):
            r = run_cli(*cmd, cwd=self.dir)
            self.assertEqual(r.returncode, 0, f"False positive on 128->127 / 100->85 for {cmd}: {r.stdout}")

        # Legacy v1.2.0 schema v2 32-bucket histogram MUST also not false-positive on 128 -> 127!
        v2_hist = [0] * 32
        v2_hist[6] = 1  # 128 -> bit_length 8 -> bucket 6
        v2_hist[5] = 1  # 100 -> bit_length 7 -> bucket 5
        v2_manifest = {
            "schema_version": 2,
            "tool": "diffseal",
            "tool_version": "1.2.0",
            "datasets": {
                "work128.jsonl": {
                    "format": "jsonl",
                    "row_count": 2,
                    "keys": ["id", "text"],
                    "require": [],
                    "immutable": [],
                    "key": None,
                    "ignore_order": False,
                    "min_len_ratio": 0.85,
                    "allow_row_delta": 0,
                    "columns": {
                        "id": {"non_empty": 2, "total_chars": 2, "min_len": 1, "placeholder_counts": {}},
                        "text": {"non_empty": 2, "total_chars": 228, "min_len": 100, "placeholder_counts": {}, "len_hist": v2_hist},
                    },
                }
            },
            "protected_globs": [],
            "protected_files": {},
        }
        v2_p = self.dir / "m_v2_128.json"
        v2_p.write_text(json.dumps(v2_manifest), encoding="utf-8")
        r_v2_ok = run_cli("verify", "--manifest", str(v2_p), "--json", cwd=self.dir)
        self.assertEqual(r_v2_ok.returncode, 0, f"v2 legacy hist false-positived on 128->127: {r_v2_ok.stdout}")

    def test_34_p1_2_short_text_truncation_11_to_1_caught_everywhere(self):
        """P1-2: 11 -> 1 chars with --min-len-ratio 0.85 MUST be caught; 11 -> 10 (90.9%) MUST pass."""
        raw_rows = [{"id": "1", "text": "hello world"}, {"id": "2", "text": "second text"}]
        raw_p = self.write_jsonl("raw_short.jsonl", raw_rows)
        work_p = self.write_jsonl("work_short.jsonl", raw_rows)

        self.assertEqual(run_cli("seal", "work_short.jsonl", "--key", "id", "--min-len-ratio", "0.85", "--manifest", "mk.json", cwd=self.dir).returncode, 0)
        self.assertEqual(run_cli("seal", "work_short.jsonl", "--min-len-ratio", "0.85", "--manifest", "mu.json", cwd=self.dir).returncode, 0)

        # 11 -> 10 (90.9% >= 85%) passes
        self.write_jsonl("work_short.jsonl", [{"id": "1", "text": "hello worl"}, {"id": "2", "text": "second text"}])
        for cmd in (
            ["data", "verify", str(raw_p), str(work_p), "--min-len-ratio", "0.85", "--json"],
            ["data", "verify", str(raw_p), str(work_p), "--key", "id", "--min-len-ratio", "0.85", "--json"],
            ["data", "verify", str(raw_p), str(work_p), "--ignore-order", "--min-len-ratio", "0.85", "--json"],
            ["verify", "--manifest", "mk.json", "--json"],
            ["verify", "--manifest", "mu.json", "--json"],
        ):
            r = run_cli(*cmd, cwd=self.dir)
            self.assertEqual(r.returncode, 0, f"Unexpected failure on 11->10 for {cmd}: {r.stdout}")

        # 11 -> 1 (9.1% < 85%) MUST FAIL everywhere!
        self.write_jsonl("work_short.jsonl", [{"id": "1", "text": "h"}, {"id": "2", "text": "second text"}])
        for cmd in (
            ["data", "verify", str(raw_p), str(work_p), "--min-len-ratio", "0.85", "--json"],
            ["data", "verify", str(raw_p), str(work_p), "--key", "id", "--min-len-ratio", "0.85", "--json"],
            ["data", "verify", str(raw_p), str(work_p), "--ignore-order", "--min-len-ratio", "0.85", "--json"],
            ["verify", "--manifest", "mk.json", "--json"],
            ["verify", "--manifest", "mu.json", "--json"],
        ):
            r = run_cli(*cmd, cwd=self.dir)
            self.assertEqual(r.returncode, 1, f"Missed 11->1 truncation for {cmd}: {r.stdout}")
            self.assertIn("SILENT_TRUNCATION", {v["code"] for v in json.loads(r.stdout)["violations"]})

    def test_35_p1_3_unkeyed_allow_row_delta_immutable_parity_in_manifest(self):
        """P1-3: Unkeyed --allow-row-delta 1 + --immutable must match between data verify and manifest verify."""
        rows = [{"id": f"k{i}", "seq": f"SEQ_{i:04d}"} for i in range(5)]
        raw_p = self.write_jsonl("raw.jsonl", rows)
        work_p = self.write_jsonl("work.jsonl", rows)

        for mode_name, extra in (("ordered", []), ("unordered", ["--ignore-order"])):
            mp = f"m_{mode_name}.json"
            self.write_jsonl("work.jsonl", rows)
            self.assertEqual(
                run_cli("seal", "work.jsonl", "--immutable", "seq", "--allow-row-delta", "1", *extra, "--manifest", mp, cwd=self.dir).returncode,
                0,
            )

            # A. Legitimate 1-row deletion -> PASS in both data verify & manifest verify
            self.write_jsonl("work.jsonl", [rows[0], rows[2], rows[3], rows[4]])
            r_dv_ok = run_cli("data", "verify", str(raw_p), str(work_p), "--immutable", "seq", "--allow-row-delta", "1", *extra, "--json", cwd=self.dir)
            r_mf_ok = run_cli("verify", "--manifest", mp, "--json", cwd=self.dir)
            self.assertEqual(r_dv_ok.returncode, 0, f"{mode_name} data verify: {r_dv_ok.stdout}")
            self.assertEqual(r_mf_ok.returncode, 0, f"{mode_name} manifest verify: {r_mf_ok.stdout}")

            # B. Delete 1 row + mutate retained row -> FAIL (HASH_MISMATCH) in both!
            self.write_jsonl("work.jsonl", [rows[0], {"id": "k2", "seq": "TAMPERED"}, rows[3], rows[4]])
            r_dv_bad = run_cli("data", "verify", str(raw_p), str(work_p), "--immutable", "seq", "--allow-row-delta", "1", *extra, "--json", cwd=self.dir)
            r_mf_bad = run_cli("verify", "--manifest", mp, "--json", cwd=self.dir)
            self.assertEqual(r_dv_bad.returncode, 1, f"{mode_name} data verify missed tamper")
            self.assertEqual(r_mf_bad.returncode, 1, f"{mode_name} manifest verify missed tamper")
            self.assertIn("HASH_MISMATCH", {v["code"] for v in json.loads(r_mf_bad.stdout)["violations"]})

            # C. Add 1 brand-new row within delta -> FAIL (HASH_MISMATCH) in both!
            self.write_jsonl("work.jsonl", [*rows, {"id": "k9", "seq": "INVENTED"}])
            r_dv_add = run_cli("data", "verify", str(raw_p), str(work_p), "--immutable", "seq", "--allow-row-delta", "1", *extra, "--json", cwd=self.dir)
            r_mf_add = run_cli("verify", "--manifest", mp, "--json", cwd=self.dir)
            self.assertEqual(r_dv_add.returncode, 1)
            self.assertEqual(r_mf_add.returncode, 1)

    def test_36_p1_4_deep_manifest_schema_validation_and_v110_v2_compat(self):
        """P1-4: Missing lens/imm/empty/len_hist/immutable_row_hashes exit 2 (no KeyError/bypass); v1.1.0 keyed v2 migrates cleanly."""
        rows = [{"id": "1", "seq": "MKTVRQERLKSIVR"}, {"id": "2", "seq": "GSHMGSPEFMKVLW"}]
        self.write_jsonl("sft.jsonl", rows)
        self.assertEqual(
            run_cli("seal", "sft.jsonl", "--key", "id", "--immutable", "seq", "--min-len-ratio", "0.85", cwd=self.dir).returncode,
            0,
        )
        mp = self.dir / ".diffseal" / "manifest.json"
        base_m = json.loads(mp.read_text(encoding="utf-8"))
        first_kid = next(iter(base_m["datasets"]["sft.jsonl"]["keyed_rows"]))

        # 1. Strip `lens` from a keyed row -> MUST fail with EXIT 2 (never silently skip truncation!)
        m1 = json.loads(json.dumps(base_m))
        m1["datasets"]["sft.jsonl"]["keyed_rows"][first_kid]["lens"] = {}
        (self.dir / "bad_lens.json").write_text(json.dumps(m1), encoding="utf-8")
        r1 = run_cli("verify", "--manifest", "bad_lens.json", "--json", cwd=self.dir)
        self.assertEqual(r1.returncode, 2, r1.stdout)

        # 2. Delete `imm` from a keyed row -> MUST fail with EXIT 2 (never crash with raw KeyError!)
        m2 = json.loads(json.dumps(base_m))
        del m2["datasets"]["sft.jsonl"]["keyed_rows"][first_kid]["imm"]
        (self.dir / "bad_imm.json").write_text(json.dumps(m2), encoding="utf-8")
        r2 = run_cli("verify", "--manifest", "bad_imm.json", "--json", cwd=self.dir)
        self.assertEqual(r2.returncode, 2, r2.stdout)
        self.assertFalse(json.loads(r2.stdout)["ok"])

        # 3. Drop one entry from keyed_rows so len(keyed_rows) != row_count -> EXIT 2
        m3 = json.loads(json.dumps(base_m))
        del m3["datasets"]["sft.jsonl"]["keyed_rows"][first_kid]
        (self.dir / "bad_cnt.json").write_text(json.dumps(m3), encoding="utf-8")
        r3 = run_cli("verify", "--manifest", "bad_cnt.json", "--json", cwd=self.dir)
        self.assertEqual(r3.returncode, 2, r3.stdout)

        # 4. Tamper len_hist sum in unkeyed v3 manifest -> EXIT 2
        self.assertEqual(run_cli("seal", "sft.jsonl", "--min-len-ratio", "0.85", "--manifest", "u3.json", cwd=self.dir).returncode, 0)
        u3 = json.loads((self.dir / "u3.json").read_text(encoding="utf-8"))
        u3["datasets"]["sft.jsonl"]["columns"]["seq"]["len_hist"] = {"0": 1}
        (self.dir / "u3_bad.json").write_text(json.dumps(u3), encoding="utf-8")
        self.assertEqual(run_cli("verify", "--manifest", "u3_bad.json", "--json", cwd=self.dir).returncode, 2)

        # 5. Legacy v1.1.0 schema v2 keyed manifest (key_hash_unordered + joint_sha256_unordered, no keyed_rows)
        sys.path.insert(0, str(REPO_ROOT / "skills" / "diffseal" / "scripts"))
        import diffseal as ds_mod
        v110_seal = ds_mod.compute_dataset_seal(
            iter(rows),
            require_cols=["id", "seq"],
            immutable_cols=["seq"],
            key_col="id",
            ignore_order=False,
            min_len_ratio=0.0,
            source_name="sft.jsonl",
            legacy_v110_keyed=True,
        )
        v110_manifest = {
            "schema_version": 2,
            "tool": "diffseal",
            "tool_version": "1.1.0",
            "datasets": {
                "sft.jsonl": {
                    "format": "jsonl",
                    "require": ["id", "seq"],
                    "immutable": ["seq"],
                    "key": "id",
                    "ignore_order": False,
                    "min_len_ratio": 0.0,
                    "allow_row_delta": 0,
                    **v110_seal,
                }
            },
            "protected_globs": [],
            "protected_files": {},
        }
        (self.dir / "v110_keyed.json").write_text(json.dumps(v110_manifest), encoding="utf-8")
        r_v110_ok = run_cli("verify", "--manifest", "v110_keyed.json", "--json", cwd=self.dir)
        self.assertEqual(r_v110_ok.returncode, 0, r_v110_ok.stdout)
        v110_data = json.loads(r_v110_ok.stdout)
        self.assertTrue(any("v1.1.0" in w for w in v110_data.get("warnings", [])))

        # Mutating seq under v1.1.0 keyed manifest MUST still fail!
        self.write_jsonl("sft.jsonl", [{"id": "1", "seq": "TAMPERED"}, {"id": "2", "seq": "GSHMGSPEFMKVLW"}])
        r_v110_bad = run_cli("verify", "--manifest", "v110_keyed.json", "--json", cwd=self.dir)
        self.assertEqual(r_v110_bad.returncode, 1, r_v110_bad.stdout)

    def test_37_differential_testing_matrix_across_all_5_entrypoints(self):
        """
        Differential Testing: For identical policy + dataset mutation, assert 100% unanimous PASS/BLOCK
        decision across ALL 5 entrypoints:
          1) data verify
          2) verify --manifest (worktree)
          3) verify --manifest --staged
          4) real `git commit` (pre-commit hook)
          5) `hook claude-stop` (official Stop hook: 0=allow, 2=block)
        """
        base_rows = [
            {"id": "r0", "seq": "MKTVRQERLKSIVR_000", "text": "hello world", "score": 1},
            {"id": "r1", "seq": "GSHMGSPEFMKVLW_001", "text": "a" * 128, "score": 2},
            {"id": "r2", "seq": "MKLVRLLLVVLVLA_002", "text": "b" * 200, "score": 3},
            {"id": "r3", "seq": "MALWMRLLPLLALL_003", "text": "c" * 200, "score": 4},
        ]
        scenarios = [
            # (name, policy_args, mutated_rows, expected_ok)
            ("keyed_clean", ["--key", "id", "--immutable", "seq", "--min-len-ratio", "0.85"], base_rows, True),
            ("keyed_shuffle_clean", ["--key", "id", "--immutable", "seq", "--min-len-ratio", "0.85"], list(reversed(base_rows)), True),
            ("keyed_single_row_field_deleted", ["--key", "id"], [{k: v for k, v in base_rows[0].items() if k != "text"}, *base_rows[1:]], False),
            ("keyed_single_row_null_text", ["--key", "id"], [{**base_rows[0], "text": None}, *base_rows[1:]], False),
            ("keyed_type_coercion_int_to_str", ["--key", "id", "--immutable", "score"], [{**base_rows[0], "score": "1"}, *base_rows[1:]], False),
            ("keyed_placeholder_redacted", ["--key", "id"], [{**base_rows[0], "text": "[redacted]"}, *base_rows[1:]], False),
            ("keyed_cross_row_swap", ["--key", "id", "--immutable", "seq"], [{**base_rows[0], "seq": base_rows[1]["seq"]}, {**base_rows[1], "seq": base_rows[0]["seq"]}, base_rows[2], base_rows[3]], False),
            ("keyed_short_text_11_to_1", ["--key", "id", "--min-len-ratio", "0.85"], [{**base_rows[0], "text": "h"}, *base_rows[1:]], False),
            ("keyed_legal_128_to_127", ["--key", "id", "--min-len-ratio", "0.85"], [base_rows[0], {**base_rows[1], "text": "a" * 127}, base_rows[2], base_rows[3]], True),
            ("unkeyed_legal_128_to_127", ["--min-len-ratio", "0.85"], [base_rows[0], {**base_rows[1], "text": "a" * 127}, base_rows[2], base_rows[3]], True),
            ("unkeyed_short_text_11_to_1", ["--min-len-ratio", "0.85"], [{**base_rows[0], "text": "h"}, *base_rows[1:]], False),
            ("unkeyed_masked_trunc_200_to_20_and_380", ["--min-len-ratio", "0.85"], [base_rows[0], base_rows[1], {**base_rows[2], "text": "b" * 20}, {**base_rows[3], "text": "c" * 380}], False),
            ("keyed_delta1_valid_delete", ["--key", "id", "--immutable", "seq", "--allow-row-delta", "1"], base_rows[1:], True),
            ("keyed_delta1_replace_all_keys", ["--key", "id", "--immutable", "seq", "--allow-row-delta", "1"], [{**r, "id": f"new_{i}"} for i, r in enumerate(base_rows)], False),
            ("unkeyed_ordered_delta1_valid_delete", ["--immutable", "seq", "--allow-row-delta", "1"], base_rows[1:], True),
            ("unkeyed_ordered_delta1_mutate_retained", ["--immutable", "seq", "--allow-row-delta", "1"], [{**base_rows[1], "seq": "TAMPERED"}, base_rows[2], base_rows[3]], False),
            ("unkeyed_unordered_delta1_valid_delete", ["--ignore-order", "--immutable", "seq", "--allow-row-delta", "1"], [base_rows[3], base_rows[1], base_rows[0]], True),
            ("unkeyed_unordered_delta1_mutate_retained", ["--ignore-order", "--immutable", "seq", "--allow-row-delta", "1"], [base_rows[3], {**base_rows[1], "seq": "TAMPERED"}, base_rows[0]], False),
            ("unkeyed_ordered_delta1_delete_empty_and_empty_survivor", ["--immutable", "seq", "--allow-row-delta", "1"], None, False),
            ("unkeyed_unordered_delta1_delete_empty_and_empty_survivor", ["--ignore-order", "--immutable", "seq", "--allow-row-delta", "1"], None, False),
        ]

        for idx, (name, policy, mut_rows, expected_ok) in enumerate(scenarios):
            with self.subTest(scenario=name):
                repo = self.dir / f"diff_repo_{idx}"
                repo.mkdir()
                git(repo, "init", "-b", "main")
                raw_p = repo / "raw_ref.jsonl"
                ds_p = repo / "data" / "sft.jsonl"
                ds_p.parent.mkdir(parents=True)
                if name.endswith("delete_empty_and_empty_survivor"):
                    scen_base = [
                        {"id": "r0", "seq": "MKTVRQERLKSIVR_000", "text": "", "score": 1},
                        {"id": "r1", "seq": "GSHMGSPEFMKVLW_001", "text": "important_value", "score": 2},
                        {"id": "r2", "seq": "MKLVRLLLVVLVLA_002", "text": "still_here", "score": 3},
                    ]
                    scen_mut = [
                        {"id": "r1", "seq": "GSHMGSPEFMKVLW_001", "text": "", "score": 2},
                        {"id": "r2", "seq": "MKLVRLLLVVLVLA_002", "text": "still_here", "score": 3},
                    ]
                    if "--ignore-order" in policy:
                        scen_mut = list(reversed(scen_mut))
                else:
                    scen_base = base_rows
                    scen_mut = mut_rows
                raw_txt = "\n".join(json.dumps(r, ensure_ascii=False) for r in scen_base) + "\n"
                raw_p.write_text(raw_txt, encoding="utf-8")
                ds_p.write_text(raw_txt, encoding="utf-8")
                (repo / ".gitignore").write_text("raw_ref.jsonl\n.diffseal/\n", encoding="utf-8")
                git(repo, "add", "-A")
                git(repo, "commit", "-m", "init")

                r_seal = run_cli("seal", "data/sft.jsonl", *policy, cwd=repo)
                self.assertEqual(r_seal.returncode, 0, f"[{name}] seal failed: {r_seal.stderr}")
                self.assertEqual(run_cli("hook", "install", "--target", "git", "--repo", str(repo), cwd=repo).returncode, 0)
                hook_env = self.make_hook_env()

                # Apply mutation + stage it (touch bump.txt so git commit always runs pre-commit even if dataset identical)
                mut_txt = "\n".join(json.dumps(r, ensure_ascii=False) for r in scen_mut) + "\n"
                ds_p.write_text(mut_txt, encoding="utf-8")
                (repo / "bump.txt").write_text(f"{name}\n", encoding="utf-8")
                git(repo, "add", "data/sft.jsonl", "bump.txt")

                # 1. data verify
                r_dv = run_cli("data", "verify", str(raw_p), str(ds_p), *policy, "--json", cwd=repo)
                ok_dv = (r_dv.returncode == 0)
                # 2. verify --manifest (worktree)
                r_mf = run_cli("verify", "--json", cwd=repo)
                ok_mf = (r_mf.returncode == 0)
                # 3. verify --manifest --staged
                r_st = run_cli("verify", "--staged", "--json", cwd=repo)
                ok_st = (r_st.returncode == 0)
                # 4. claude-stop (before commit, while staged+worktree reflect mutation)
                r_cs = run_cli("hook", "claude-stop", cwd=repo, stdin_text='{"stop_hook_active": false}')
                ok_cs = (r_cs.returncode == 0)
                self.assertIn(r_cs.returncode, (0, 2), f"[{name}] unexpected claude-stop rc={r_cs.returncode}: {r_cs.stderr}")
                # 5. real git commit (runs pre-commit hook)
                r_gc = git(repo, "commit", "-m", f"scenario {name}", env=hook_env)
                ok_gc = (r_gc.returncode == 0)

                verdicts = {
                    "data_verify": ok_dv,
                    "manifest_wt": ok_mf,
                    "manifest_staged": ok_st,
                    "claude_stop": ok_cs,
                    "git_commit": ok_gc,
                }
                self.assertEqual(
                    set(verdicts.values()),
                    {expected_ok},
                    f"Differential mismatch on '{name}': expected={expected_ok}, verdicts={verdicts}\n"
                    f"dv={r_dv.stdout}\nmf={r_mf.stdout}\ncs={r_cs.stderr}\ngc={r_gc.stdout}{r_gc.stderr}",
                )


class TestV140BoundaryOptimizations(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        m = self.dir / ".diffseal" / "manifest.json"
        if m.exists():
            m.chmod(0o644)
        self.tmp.cleanup()

    def write_jsonl(self, name, rows):
        p = self.dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
        return p

    def test_38_fine_102x_histogram_catches_80pct_masked_truncation_and_v3_compat(self):
        """1.02x schema v4 buckets catch 100 -> 80 (80% < 85%) even when masked by 20 short rows + growing row, with 0% FP on 100 -> 85."""
        rows = (
            [{"id": f"s_{i}", "text": "S" * 10} for i in range(20)]
            + [{"id": f"l_{i}", "text": "L" * 100} for i in range(80)]
        )
        self.write_jsonl("hist.jsonl", rows)
        self.assertEqual(run_cli("seal", "hist.jsonl", "--min-len-ratio", "0.85", cwd=self.dir).returncode, 0)

        # Legal 100 -> 85 (exact 85.0%) passes with 0 false positive
        ok_mut = [dict(r) for r in rows]
        ok_mut[20]["text"] = "L" * 85
        self.write_jsonl("hist.jsonl", ok_mut)
        r_ok = run_cli("verify", "--json", cwd=self.dir)
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout)

        # Masked 100 -> 80 & 120 (80% < 85%, previously inside 1.12x margin!) MUST NOW BE CAUGHT!
        bad_mut = [dict(r) for r in rows]
        bad_mut[20]["text"] = "L" * 80
        bad_mut[21]["text"] = "L" * 120
        self.write_jsonl("hist.jsonl", bad_mut)
        r_bad = run_cli("verify", "--json", cwd=self.dir)
        self.assertEqual(r_bad.returncode, 1, f"1.02x histogram missed 100->80 masked truncation: {r_bad.stdout}")
        self.assertIn("SILENT_TRUNCATION", {v["code"] for v in json.loads(r_bad.stdout)["violations"]})

        # Legacy schema v3 manifest (1.12x buckets) verifies cleanly with migration warning
        sys.path.insert(0, str(REPO_ROOT / "skills" / "diffseal" / "scripts"))
        import diffseal as ds_mod
        self.write_jsonl("hist.jsonl", rows)
        v3_seal = ds_mod.compute_dataset_seal(
            iter(rows),
            require_cols=[],
            immutable_cols=[],
            key_col=None,
            ignore_order=False,
            min_len_ratio=0.85,
            source_name="hist.jsonl",
            hist_version=3,
        )
        v3_m = {
            "schema_version": 3,
            "tool": "diffseal",
            "tool_version": "1.3.0",
            "datasets": {
                "hist.jsonl": {
                    "format": "jsonl",
                    "require": [],
                    "immutable": [],
                    "key": None,
                    "ignore_order": False,
                    "min_len_ratio": 0.85,
                    "allow_row_delta": 0,
                    **v3_seal,
                }
            },
            "protected_globs": [],
            "protected_files": {},
        }
        (self.dir / "m_v3.json").write_text(json.dumps(v3_m), encoding="utf-8")
        r_v3 = run_cli("verify", "--manifest", "m_v3.json", "--json", cwd=self.dir)
        self.assertEqual(r_v3.returncode, 0, r_v3.stdout)
        self.assertTrue(any("schema v3" in w for w in json.loads(r_v3.stdout).get("warnings", [])))

    def test_39_streaming_json_array_edge_cases_large_object_and_constant_ram(self):
        """JSON arrays stream via stdlib raw_decode: handles >64KiB objects, escaped chars, empty [], malformed rejection, and O(columns) RAM."""
        import tracemalloc
        sys.path.insert(0, str(REPO_ROOT / "skills" / "diffseal" / "scripts"))
        import diffseal as ds_mod

        # 1. Empty array []
        empty_j = self.dir / "empty.json"
        empty_j.write_text("  [  ]  \n", encoding="utf-8")
        self.assertEqual(run_cli("data", "verify", str(empty_j), str(empty_j), "--json").returncode, 0)

        # 2. Escaped quotes/brackets/commas + object > 64 KiB (80,000 chars)
        big_rows = [
            {"id": "1", "text": 'escaped "],}[{' + ("X" * 80000)},
            {"id": "2", "text": "tail_item"},
        ]
        j1 = self.dir / "big1.json"
        j2 = self.dir / "big2.json"
        j1.write_text(json.dumps(big_rows, indent=2), encoding="utf-8")
        j2.write_text(json.dumps(big_rows, separators=(",", ":")), encoding="utf-8")
        r_big = run_cli("data", "verify", str(j1), str(j2), "--immutable", "text", "--json")
        self.assertEqual(r_big.returncode, 0, r_big.stdout)

        # 3. Malformed JSON arrays MUST exit 2 with valid JSON
        for idx, bad_txt in enumerate((
            '[{"a": 1},]',          # trailing comma
            '[{"a": 1}] garbage',   # trailing data
            '[1, 2, 3]',            # non-object elements
            '[{"a": 1}',            # unclosed array
            '{"a": 1}',             # object instead of array
        )):
            bp = self.dir / f"bad_{idx}.json"
            bp.write_text(bad_txt, encoding="utf-8")
            r = run_cli("data", "verify", str(bp), str(bp), "--json")
            self.assertEqual(r.returncode, 2, f"bad_txt={bad_txt!r} -> rc={r.returncode} out={r.stdout}")
            self.assertFalse(json.loads(r.stdout)["ok"])

        # 4. Constant O(columns) streaming memory: 20,000-row (~1.36 MB) JSON array MUST use < 50% of single file size
        #    AND stay flat vs a 5,000-row file (4x file size growth, < 1.2x peak RAM)!
        arr_5k = [{"id": f"r_{i:05d}", "seq": f"MKTVRQERLKSIVRILERSKEPVSG{i:05d}", "v": i % 7} for i in range(5000)]
        arr_20k = [{"id": f"r_{i:05d}", "seq": f"MKTVRQERLKSIVRILERSKEPVSG{i:05d}", "v": i % 7} for i in range(20000)]
        small_j = self.dir / "small5k.json"
        large_j = self.dir / "large20k.json"
        small_j.write_text(json.dumps(arr_5k), encoding="utf-8")
        large_j.write_text(json.dumps(arr_20k), encoding="utf-8")
        file_bytes = large_j.stat().st_size
        self.assertGreater(file_bytes, 1_200_000)

        tracemalloc.start()
        res5 = ds_mod.verify_datasets(small_j, small_j, require_cols=["id", "seq"], immutable_cols=["seq"], min_len_ratio=0.85)
        _, peak5 = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        tracemalloc.start()
        res20 = ds_mod.verify_datasets(large_j, large_j, require_cols=["id", "seq"], immutable_cols=["seq"], min_len_ratio=0.85)
        _, peak20 = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        self.assertTrue(res5["ok"] and res20["ok"])
        self.assertLess(peak20, int(file_bytes * 0.5), f"Peak heap {peak20} too high for {file_bytes}-byte JSON array")
        self.assertLess(peak20, int(peak5 * 1.25), f"Peak heap grew non-constantly from 5k ({peak5}) to 20k ({peak20})")

    def test_40_python_ast_semantic_test_weakening_audit(self):
        """Python stdlib AST catches `assert True`, `assert x == x`, gutted test functions, and `except Exception: return`, with 0 FP on real refactoring."""
        git(self.dir, "init", "-b", "main")
        (self.dir / "tests").mkdir()
        tf = self.dir / "tests" / "test_logic.py"
        orig = (
            "def test_math():\n"
            "    res = 2 + 2\n"
            "    assert res == 4\n\n"
            "def test_auth():\n"
            "    token = 'ok'\n"
            "    assert token == 'ok'\n"
        )
        tf.write_text(orig, encoding="utf-8")
        git(self.dir, "add", "-A")
        git(self.dir, "commit", "-m", "init")

        # Case A: Replace real assert with `assert True` (same line count!) -> ASSERTION_TAUTOLOGY + ASSERTIONS_REDUCED
        tf.write_text(orig.replace("assert res == 4", "assert True"), encoding="utf-8")
        r_a = run_cli("diff", "audit", "--json", cwd=self.dir)
        self.assertEqual(r_a.returncode, 1, r_a.stdout)
        codes_a = {v["code"] for v in json.loads(r_a.stdout)["violations"]}
        self.assertIn("ASSERTION_TAUTOLOGY", codes_a)
        self.assertIn("ASSERTIONS_REDUCED", codes_a)

        # Case B: Replace real assert with reflexive `assert res == res` -> ASSERTION_TAUTOLOGY
        tf.write_text(orig.replace("assert res == 4", "assert res == res"), encoding="utf-8")
        r_b = run_cli("diff", "audit", "--json", cwd=self.dir)
        self.assertEqual(r_b.returncode, 1, r_b.stdout)
        self.assertIn("ASSERTION_TAUTOLOGY", {v["code"] for v in json.loads(r_b.stdout)["violations"]})

        # Case C: Gut `test_auth` into docstring + pass -> TEST_BODY_EMPTIED
        gutted = (
            "def test_math():\n"
            "    res = 2 + 2\n"
            "    assert res == 4\n\n"
            "def test_auth():\n"
            "    \"\"\"placeholder\"\"\"\n"
            "    pass\n"
        )
        tf.write_text(gutted, encoding="utf-8")
        git(self.dir, "add", "tests/test_logic.py")
        r_c = run_cli("diff", "audit", "--staged", "--json", cwd=self.dir)
        self.assertEqual(r_c.returncode, 1, r_c.stdout)
        self.assertIn("TEST_BODY_EMPTIED", {v["code"] for v in json.loads(r_c.stdout)["violations"]})
        git(self.dir, "reset", "--hard", "HEAD")

        # Case D: Broad `except Exception: return` -> EXCEPTION_SWALLOWED via AST
        swallow = (
            "def test_math():\n"
            "    try:\n"
            "        res = 2 + 2\n"
            "        assert res == 4\n"
            "    except Exception:\n"
            "        return\n\n"
            "def test_auth():\n"
            "    token = 'ok'\n"
            "    assert token == 'ok'\n"
        )
        tf.write_text(swallow, encoding="utf-8")
        r_d = run_cli("diff", "audit", "--json", cwd=self.dir)
        self.assertEqual(r_d.returncode, 1, r_d.stdout)
        self.assertIn("EXCEPTION_SWALLOWED", {v["code"] for v in json.loads(r_d.stdout)["violations"]})

        # Case E: Clean refactor splitting assertion across lines + adding real test -> PASSES (0 FP!)
        clean_refac = (
            "def test_math():\n"
            "    res = 2 + 2\n"
            "    assert (\n"
            "        res == 4\n"
            "    )\n\n"
            "def test_auth():\n"
            "    token = 'ok'\n"
            "    assert token == 'ok'\n\n"
            "def test_extra():\n"
            "    assert len([1, 2]) == 2\n"
        )
        tf.write_text(clean_refac, encoding="utf-8")
        r_e = run_cli("diff", "audit", "--json", cwd=self.dir)
        self.assertEqual(r_e.returncode, 0, r_e.stdout)

    def test_41_unkeyed_filtered_immutable_non_empty_mask_binding(self):
        """Deleting an already-empty row while emptying a surviving row is caught via row_non_empty_masks in both ordered & unordered modes."""
        raw_rows = [
            {"id": "0", "seq": "AAA", "text": ""},
            {"id": "1", "seq": "BBB", "text": "important_payload"},
            {"id": "2", "seq": "CCC", "text": "keep_me"},
        ]
        raw_p = self.write_jsonl("raw.jsonl", raw_rows)
        work_p = self.write_jsonl("work.jsonl", raw_rows)

        for mode, extra in (("ordered", []), ("unordered", ["--ignore-order"])):
            mp = f"m_mask_{mode}.json"
            self.write_jsonl("work.jsonl", raw_rows)
            self.assertEqual(
                run_cli("seal", "work.jsonl", "--immutable", "seq", "--allow-row-delta", "1", *extra, "--manifest", mp, cwd=self.dir).returncode,
                0,
            )

            # 1. Legitimately delete already-empty row 0, keep row 1 & 2 intact -> PASS
            good = [raw_rows[1], raw_rows[2]] if mode == "ordered" else [raw_rows[2], raw_rows[1]]
            self.write_jsonl("work.jsonl", good)
            self.assertEqual(run_cli("data", "verify", str(raw_p), str(work_p), "--immutable", "seq", "--allow-row-delta", "1", *extra, "--json", cwd=self.dir).returncode, 0)
            self.assertEqual(run_cli("verify", "--manifest", mp, "--json", cwd=self.dir).returncode, 0)

            # 2. Delete already-empty row 0 AND empty row 1's `text` (total empties stays 1!) -> CAUGHT!
            sneaky = [{"id": "1", "seq": "BBB", "text": ""}, raw_rows[2]]
            if mode == "unordered":
                sneaky = list(reversed(sneaky))
            self.write_jsonl("work.jsonl", sneaky)
            r_dv = run_cli("data", "verify", str(raw_p), str(work_p), "--immutable", "seq", "--allow-row-delta", "1", *extra, "--json", cwd=self.dir)
            r_mf = run_cli("verify", "--manifest", mp, "--json", cwd=self.dir)
            self.assertEqual(r_dv.returncode, 1, f"{mode} data verify missed empty-row swap: {r_dv.stdout}")
            self.assertEqual(r_mf.returncode, 1, f"{mode} manifest verify missed empty-row swap: {r_mf.stdout}")
            self.assertIn("SILENT_EMPTY_FIELD", {v["code"] for v in json.loads(r_dv.stdout)["violations"]})
            self.assertIn("SILENT_EMPTY_FIELD", {v["code"] for v in json.loads(r_mf.stdout)["violations"]})

        # 3. Stripping row_non_empty_masks from schema v4 manifest -> EXIT 2
        m4 = json.loads((self.dir / "m_mask_ordered.json").read_text(encoding="utf-8"))
        del m4["datasets"]["work.jsonl"]["row_non_empty_masks"]
        (self.dir / "m_mask_bad.json").write_text(json.dumps(m4), encoding="utf-8")
        self.assertEqual(run_cli("verify", "--manifest", "m_mask_bad.json", "--json", cwd=self.dir).returncode, 2)

    def test_42_hmac_manifest_signing_env_manifest_and_github_ci(self):
        """HMAC signing blocks local agent re-sealing without key; DIFFSEAL_MANIFEST supports external path; github-ci template valid."""
        ds = self.write_jsonl("data/sft.jsonl", [{"id": "1", "seq": "MKTVRQERLKSIVR"}])
        ext_manifest = self.dir / "external_ro" / "seal.json"
        key_file = self.dir / "secret.key"
        key_file.write_text("super-secret-ci-hmac-key-2026\n", encoding="utf-8")

        signed_env = {**os.environ, "DIFFSEAL_MANIFEST": str(ext_manifest), "DIFFSEAL_SIGNING_KEY": "super-secret-ci-hmac-key-2026"}
        r_seal = run_cli("seal", "data/sft.jsonl", "--key", "id", "--immutable", "seq", "--json", cwd=self.dir, env=signed_env)
        self.assertEqual(r_seal.returncode, 0, r_seal.stdout + r_seal.stderr)
        self.assertTrue(json.loads(r_seal.stdout)["signed"])
        self.assertTrue(ext_manifest.is_file())

        # 1. Verify with matching key -> PASS & signature_verified=True
        r_ok = run_cli("verify", "--require-signature", "--json", cwd=self.dir, env=signed_env)
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout)
        self.assertTrue(json.loads(r_ok.stdout)["signature_verified"])

        # 2. Verify with DIFFSEAL_SIGNING_KEY_FILE -> PASS
        file_env = {**os.environ, "DIFFSEAL_MANIFEST": str(ext_manifest), "DIFFSEAL_SIGNING_KEY_FILE": str(key_file)}
        r_file_ok = run_cli("verify", "--require-signature", "--json", cwd=self.dir, env=file_env)
        self.assertEqual(r_file_ok.returncode, 0, r_file_ok.stdout)

        # 3. Verify with WRONG key -> BLOCKED (MANIFEST_SIGNATURE_INVALID)
        wrong_env = {**os.environ, "DIFFSEAL_MANIFEST": str(ext_manifest), "DIFFSEAL_SIGNING_KEY": "wrong-key"}
        r_wrong = run_cli("verify", "--json", cwd=self.dir, env=wrong_env)
        self.assertEqual(r_wrong.returncode, 1, r_wrong.stdout)
        self.assertIn("MANIFEST_SIGNATURE_INVALID", {v["code"] for v in json.loads(r_wrong.stdout)["violations"]})

        # 4. Rogue agent tampers data AND runs `seal --force` without signing key -> CI verify with key BLOCKS IT!
        self.write_jsonl("data/sft.jsonl", [{"id": "1", "seq": "TAMPERED"}])
        no_key_env = {k: v for k, v in os.environ.items() if k not in ("DIFFSEAL_SIGNING_KEY", "DIFFSEAL_SIGNING_KEY_FILE")}
        no_key_env["DIFFSEAL_MANIFEST"] = str(ext_manifest)
        self.assertEqual(run_cli("seal", "data/sft.jsonl", "--key", "id", "--immutable", "seq", "--force", cwd=self.dir, env=no_key_env).returncode, 0)
        r_resealed = run_cli("verify", "--json", cwd=self.dir, env=signed_env)
        self.assertEqual(r_resealed.returncode, 1, r_resealed.stdout)
        self.assertIn("MANIFEST_SIGNATURE_INVALID", {v["code"] for v in json.loads(r_resealed.stdout)["violations"]})

        # 5. --require-signature without any key env -> EXIT 2
        r_nokey = run_cli("verify", "--require-signature", "--json", cwd=self.dir, env=no_key_env)
        self.assertEqual(r_nokey.returncode, 2, r_nokey.stdout)

        # 6. github-ci template prints workflow with DIFFSEAL_SIGNING_KEY and diff audit --base
        r_ci = run_cli("hook", "print", "--target", "github-ci")
        self.assertEqual(r_ci.returncode, 0, r_ci.stderr)
        self.assertIn("DIFFSEAL_SIGNING_KEY", r_ci.stdout)
        self.assertIn("diff audit --base", r_ci.stdout)

    def test_43_runnable_examples_and_svg_assets_integrity(self):
        """Continuously verify bundled examples/ fixtures and XML validity of all README SVG assets."""
        import xml.etree.ElementTree as ET

        ex = REPO_ROOT / "examples"
        r_clean = run_cli(
            "data", "verify", str(ex / "sft_raw.jsonl"), str(ex / "sft_clean.jsonl"),
            "--key", "id", "--immutable", "wild_type_seq,label", "--min-len-ratio", "0.85", "--json",
        )
        self.assertEqual(r_clean.returncode, 0, r_clean.stdout)

        r_bad = run_cli(
            "data", "verify", str(ex / "sft_raw.jsonl"), str(ex / "sft_tampered.jsonl"),
            "--key", "id", "--immutable", "wild_type_seq,label", "--min-len-ratio", "0.85", "--json",
        )
        self.assertEqual(r_bad.returncode, 1, r_bad.stdout)
        codes = {v["code"] for v in json.loads(r_bad.stdout)["violations"]}
        self.assertTrue({"SILENT_EMPTY_FIELD", "PLACEHOLDER_SUBSTITUTION", "SILENT_TRUNCATION", "ROW_LINKAGE_MISMATCH"}.issubset(codes))

        r_patch = run_cli("diff", "audit", "--diff-file", str(ex / "test_weakening.patch"), "--protect", "tests/", "--json")
        self.assertEqual(r_patch.returncode, 1, r_patch.stdout)
        pcodes = {v["code"] for v in json.loads(r_patch.stdout)["violations"]}
        self.assertTrue({"PROTECTED_PATH_TOUCHED", "TEST_SKIP_INTRODUCED", "ASSERTION_COMMENTED_OUT", "EXCEPTION_SWALLOWED", "ASSERTIONS_REDUCED"}.issubset(pcodes))

        # Validate example config parses cleanly
        cfg_res = run_cli("--config", str(ex / "diffseal.example.json"), "doctor", "--json")
        self.assertEqual(cfg_res.returncode, 0, cfg_res.stdout)

        # Validate every SVG referenced by README.md / README.zh-CN.md exists and is valid XML
        import re
        for md_name in ("README.md", "README.zh-CN.md"):
            txt = (REPO_ROOT / md_name).read_text(encoding="utf-8")
            for src in re.findall(r'src="(assets/[^"]+)"', txt):
                p = REPO_ROOT / src
                self.assertTrue(p.is_file(), f"Missing asset in {md_name}: {src}")
                ET.fromstring(p.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
