#!/usr/bin/env python3
"""Isolated sandbox unit tests for fbk v1.2.0 disk audit & manifest-driven purge."""

from __future__ import annotations

import gzip
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
FBK_PATH = SCRIPTS_DIR / "fbk.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
import fbk_disk  # noqa: E402


def run_cmd(cmd, cwd=None, env=None):
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=merged_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def age_tree(path: Path, hours_ago: float = 48.0) -> None:
    ts = int(time.time() - hours_ago * 3600)
    if not os.path.lexists(path):
        return
    if path.is_symlink():
        return
    if path.is_file():
        os.utime(path, (ts, ts))
        return
    for r_dir, dnames, fnames in os.walk(path, followlinks=False):
        for fn in fnames:
            fp = os.path.join(r_dir, fn)
            if not os.path.islink(fp):
                try:
                    os.utime(fp, (ts, ts))
                except OSError:
                    pass
        for dn in dnames:
            dp = os.path.join(r_dir, dn)
            if not os.path.islink(dp):
                try:
                    os.utime(dp, (ts, ts))
                except OSError:
                    pass
    try:
        os.utime(path, (ts, ts))
    except OSError:
        pass


def write_file_sized(path: Path, size: int = 8192, data: bytes = b"A", hours_ago: float = 48.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if len(data) == 1:
        path.write_bytes(data * size)
    else:
        path.write_bytes(data)
    ts = int(time.time() - hours_ago * 3600)
    os.utime(path, (ts, ts))
    return path


def read_tsv_gz_or_plain(path: Path):
    if str(path).endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return fh.read()
    return path.read_text(encoding="utf-8")


class TestFbkDiskEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory(prefix="fbk-disk-test-")
        self.tmp = Path(os.path.realpath(self.tmp_obj.name))
        self.root = self.tmp / "scan-root"
        self.root.mkdir(parents=True)
        self.state_dir = self.tmp / "state"
        self.state_dir.mkdir(parents=True)
        self.env = {"FBK_STATE_DIR": str(self.state_dir)}

    def tearDown(self) -> None:
        # Restore permissions inside sandbox so TemporaryDirectory can remove everything cleanly
        for r_dir, dnames, fnames in os.walk(self.tmp, followlinks=False):
            try:
                os.chmod(r_dir, 0o755)
            except OSError:
                pass
            for fn in fnames:
                fp = os.path.join(r_dir, fn)
                if not os.path.islink(fp):
                    try:
                        os.chmod(fp, 0o644)
                    except OSError:
                        pass
        self.tmp_obj.cleanup()

    def run_fbk(self, args):
        return run_cmd([sys.executable, str(FBK_PATH)] + args, env=self.env)

    def test_01_audit_disk_metrics_symlinks_dataless_tsv_and_proc(self) -> None:
        # Regular files across L1/L2 with multiple extensions and a hardlink pair
        proj = self.root / "project-a"
        big_bin = write_file_sized(proj / "assets" / "blob.bin", 65536, b"B")
        write_file_sized(proj / "logs" / "run.log", 4096, b"L")
        hl_copy = proj / "assets" / "blob-hardlink.bin"
        os.link(big_bin, hl_copy)
        age_tree(proj, 72)

        # External target & looping symlinks (must NOT be followed)
        outside = self.tmp / "outside-target"
        write_file_sized(outside / "huge.dat", 131072, b"X")
        os.symlink(outside, self.root / "ext-link")
        os.symlink(self.root, self.root / "self-loop")

        tsv_path = self.tmp / "audit.tsv"
        tsv_gz_path = self.tmp / "audit.tsv.gz"
        res = self.run_fbk(
            [
                "audit-disk",
                "--root",
                str(self.root),
                "--depth",
                "2",
                "--top",
                "20",
                "--idle-hours",
                "24",
                "--out-tsv",
                str(tsv_path),
                "--json",
            ]
        )
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        data = json.loads(res.stdout)
        self.assertEqual(data["command"], "audit-disk")
        self.assertEqual(len(data["root_summaries"]), 1)
        rs = data["root_summaries"][0]
        self.assertEqual(rs["file_count"], 3)
        self.assertGreaterEqual(rs["hardlink_count"], 2)
        self.assertEqual(rs["symlink_count"], 2)
        # External 128 KiB file must NOT be counted
        self.assertLess(rs["logical_bytes"], 100000)
        self.assertTrue(any(e["ext"] == ".bin" for e in rs["top_extensions"]))
        self.assertTrue(data["df_baseline"])
        self.assertIn("local_snapshots", data)
        self.assertTrue(tsv_path.is_file())
        self.assertIn("allocated_bytes", tsv_path.read_text(encoding="utf-8").splitlines()[0])

        # Also test --out-tsv .gz & --no-proc-check
        res_gz = self.run_fbk(
            [
                "audit-disk",
                "--root",
                str(self.root),
                "--no-proc-check",
                "--out-tsv",
                str(tsv_gz_path),
                "--format",
                "json",
            ]
        )
        self.assertEqual(res_gz.returncode, 0, res_gz.stderr)
        d_gz = json.loads(res_gz.stdout)
        self.assertEqual(d_gz["active_proc_check"]["lsof_status"], "skipped")
        self.assertIn("top_extensions", read_tsv_gz_or_plain(tsv_gz_path).splitlines()[0])

        # Mock dataless stat flag detection (must count dataless_count and allocate 0 bytes)
        real_stat = os.lstat(big_bin)

        class _FakeStat:
            st_mode = real_stat.st_mode
            st_mtime = real_stat.st_mtime
            st_size = 999999
            st_blocks = 2048
            st_nlink = 1
            st_dev = real_stat.st_dev
            st_ino = real_stat.st_ino
            st_flags = fbk_disk.MACOS_DATALESS_FLAG

        self.assertTrue(fbk_disk.is_dataless_stat(_FakeStat()))
        self.assertEqual(fbk_disk.stat_allocated_bytes(_FakeStat()), 0)

        with mock.patch("fbk_disk.is_dataless_stat", return_value=True):
            dl_res = fbk_disk.audit_disk([str(self.root)], depth=1, no_proc_check=True)
        self.assertGreaterEqual(dl_res["root_summaries"][0]["dataless_count"], 3)
        self.assertEqual(dl_res["root_summaries"][0]["allocated_bytes"], 0)

    def test_02_purge_plan_categories_and_decoupled_apply_guard(self) -> None:
        # Build all 10 built-in categories
        write_file_sized(self.root / "job" / "overlay.tar", 8192)
        write_file_sized(self.root / "job" / "build-oci" / "layer.tar", 8192)
        write_file_sized(self.root / "job" / "oci-layout" / "blobs" / "sha256-aaa", 8192)
        write_file_sized(self.root / "job" / "node_modules" / "pkg" / "index.js", 4096)
        write_file_sized(self.root / "job" / "vendor" / "dep.tgz", 4096)
        write_file_sized(self.root / "job" / "gocache" / "00" / "obj", 4096)
        write_file_sized(self.root / "job" / "build" / "bin" / "app", 4096)
        write_file_sized(self.root / "job" / ".venv" / "lib.py", 4096)
        write_file_sized(self.root / "job" / "ATTEMPT-01" / "out.txt", 4096)
        write_file_sized(self.root / "job" / "scan" / "vulnerability.db", 8192)
        write_file_sized(self.root / "DerivedData" / "DemoApp-abc" / "build.o", 4096)
        write_file_sized(self.root / "Caches" / "third-party-tool" / "cache.bin", 4096)
        write_file_sized(self.root / "tmp-old-scratch" / "scratch.dat", 4096)
        age_tree(self.root, 72)

        # Decoupled guard: --apply without --from-manifest MUST fail closed (exit 2)
        refused = self.run_fbk(["purge", "--root", str(self.root), "--apply", "--json"])
        self.assertEqual(refused.returncode, 2)
        refused_data = json.loads(refused.stdout)
        self.assertFalse(refused_data["apply"])
        self.assertIn("--from-manifest", refused_data["errors"][0])
        self.assertTrue((self.root / "job" / "overlay.tar").exists())

        # Full planning mode with .tsv.gz manifest
        manifest_gz = self.tmp / "candidates.tsv.gz"
        plan_res = self.run_fbk(
            [
                "purge",
                "--root",
                str(self.root),
                "--category",
                "all",
                "--manifest-out",
                str(manifest_gz),
                "--json",
            ]
        )
        self.assertEqual(plan_res.returncode, 0, plan_res.stderr or plan_res.stdout)
        plan = json.loads(plan_res.stdout)
        self.assertTrue(plan["assertions"]["all_passed"], json.dumps(plan["assertions"], indent=2))
        found_cats = {c["category"] for c in plan["candidates"]}
        self.assertEqual(found_cats, set(fbk_disk.PURGE_CATEGORIES))

        # Check exact 7 TSV columns
        raw_lines = [
            ln for ln in read_tsv_gz_or_plain(manifest_gz).splitlines() if ln.strip() and not ln.startswith("#")
        ]
        self.assertEqual(
            raw_lines[0].split("\t"),
            ["tier", "category", "path", "allocated_bytes", "logical_bytes", "file_count", "protection_check"],
        )
        self.assertEqual(len(raw_lines) - 1, len(plan["candidates"]))

        # Category filter check
        flt = self.run_fbk(["purge", "--root", str(self.root), "--category", "oci,scan_db", "--json"])
        self.assertEqual(flt.returncode, 0)
        flt_cats = {c["category"] for c in json.loads(flt.stdout)["candidates"]}
        self.assertEqual(flt_cats, {"oci", "scan_db"})

    def test_03_two_layer_protection_and_inode_hard_block(self) -> None:
        # Protected original file (outside candidate tree) hardlinked into a candidate dir
        kept_dir = self.tmp / "kept-evidence"
        kept_file = write_file_sized(kept_dir / "evidence.bin", 4096, b"E")
        hl_candidate = self.root / "job-hl" / "node_modules"
        hl_candidate.mkdir(parents=True)
        os.link(kept_file, hl_candidate / "alias.bin")

        # Pure redacted dev\tinode protect manifest entry (path redacted!)
        redacted_target = write_file_sized(self.root / "job-redacted" / "build-oci" / "secret.bin", 4096, b"S")
        rst = os.lstat(redacted_target)

        # Layer 1 sentinels/keywords
        write_file_sized(self.root / "task-a" / "DONE" / "node_modules" / "x.js", 1024)
        write_file_sized(self.root / "task-b" / "Caches" / "com.apple.Safari" / "c.db", 1024)
        write_file_sized(self.root / "task-c" / "node_modules" / ".fbk-keep", 16)
        write_file_sized(self.root / "Application Support" / "orca" / "node_modules" / "k.js", 1024)
        write_file_sized(self.root / "task-d" / "golden-keep" / "build-oci" / "x.tar", 1024)

        # Layer 2 scoping:
        #   - task-finance-01/ATTEMPT-1/node_modules -> MUST BE BLOCKED
        #   - task-normal-01/source/finance-sdk/node_modules -> MUST BE ALLOWED
        #   - task-normal-01/node_modules/rollback-util -> MUST BE ALLOWED
        #   - task-custom-01/vendor -> blocked via --task-protect-keyword custom
        #   - task-normal-02/source/custom-lib/vendor -> allowed even with --task-protect-keyword custom
        write_file_sized(self.root / "task-finance-01" / "ATTEMPT-1" / "node_modules" / "a.js", 1024)
        write_file_sized(self.root / "task-normal-01" / "source" / "finance-sdk" / "node_modules" / "b.js", 1024)
        write_file_sized(self.root / "task-normal-01" / "node_modules" / "rollback-util" / "c.js", 1024)
        write_file_sized(self.root / "task-custom-01" / "vendor" / "d.tgz", 1024)
        write_file_sized(self.root / "task-normal-02" / "source" / "custom-lib" / "vendor" / "e.tgz", 1024)
        age_tree(self.root, 72)

        # Build gzipped protect manifest mixing header path and redacted inode table
        pm_paths = self.tmp / "protected-paths.tsv.gz"
        with gzip.open(pm_paths, "wt", encoding="utf-8") as fh:
            fh.write("path\treason\n")
            fh.write(f"{kept_dir}\tkept-evidence\n")

        pm_inodes = self.tmp / "protected-inodes.tsv"
        pm_inodes.write_text(f"{rst.st_dev}\t{rst.st_ino}\t<REDACTED>\n", encoding="utf-8")

        res = self.run_fbk(
            [
                "purge",
                "--root",
                str(self.root),
                "--protect-manifest",
                str(pm_paths),
                "--protect-manifest",
                str(pm_inodes),
                "--protect-keyword",
                "golden-keep",
                "--task-protect-keyword",
                "custom",
                "--json",
            ]
        )
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        data = json.loads(res.stdout)
        cand_paths = {c["path"] for c in data["candidates"]}
        blocked_paths = {b["path"]: b["reasons"] for b in data["blocked_items"]}

        # Hardlink alias and redacted inode target MUST be blocked
        self.assertNotIn(str(hl_candidate), cand_paths)
        self.assertTrue(any("inode" in r for r in blocked_paths.get(str(hl_candidate), [])))
        self.assertNotIn(str(self.root / "job-redacted" / "build-oci"), cand_paths)
        self.assertTrue(any("inode" in r for r in blocked_paths.get(str(self.root / "job-redacted" / "build-oci"), [])))

        # Layer 1 MUST be blocked
        for must_block in (
            str(self.root / "task-c" / "node_modules"),
            str(self.root / "Application Support" / "orca" / "node_modules"),
            str(self.root / "task-d" / "golden-keep" / "build-oci"),
            str(self.root / "task-finance-01" / "ATTEMPT-1"),
            str(self.root / "task-custom-01" / "vendor"),
        ):
            self.assertNotIn(must_block, cand_paths, f"Should have blocked {must_block}")

        # Layer 2 nested-container false positives MUST be allowed
        for must_allow in (
            str(self.root / "task-normal-01" / "source" / "finance-sdk" / "node_modules"),
            str(self.root / "task-normal-01" / "node_modules"),
            str(self.root / "task-normal-02" / "source" / "custom-lib" / "vendor"),
        ):
            self.assertIn(must_allow, cand_paths, f"Should have allowed {must_allow}")

    def test_04_global_inode_dedup_and_hardlink_linkage_groups(self) -> None:
        # Two candidates sharing a 64 KiB hardlinked file (must appear as an intra-candidate linkage group)
        d1 = self.root / "pkg-a" / "node_modules"
        d2 = self.root / "pkg-b" / "node_modules"
        f1 = write_file_sized(d1 / "shared.bin", 65536, b"H")
        d2.mkdir(parents=True, exist_ok=True)
        os.link(f1, d2 / "shared.bin")

        # External retained file hardlinked into d3 (must trigger external hardlink warning)
        external = write_file_sized(self.tmp / "external-store" / "blob.bin", 32768, b"E")
        d3 = self.root / "pkg-c" / "vendor"
        d3.mkdir(parents=True, exist_ok=True)
        os.link(external, d3 / "blob.bin")
        age_tree(self.root, 72)

        res = self.run_fbk(["purge", "--root", str(self.root), "--json"])
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        dedup = json.loads(res.stdout)["dedup"]
        self.assertLess(dedup["dedup_allocated_bytes"], dedup["simple_sum_allocated_bytes"])
        self.assertGreaterEqual(len(dedup["intra_candidate_groups"]), 1)
        grp_paths = set(dedup["intra_candidate_groups"][0]["paths"])
        self.assertEqual(grp_paths, {str(d1), str(d2)})
        self.assertGreaterEqual(dedup["externally_linked_inode_count"], 1)
        self.assertGreater(dedup["externally_linked_bytes"], 0)
        self.assertLess(dedup["fully_reclaimable_dedup_bytes"], dedup["dedup_allocated_bytes"])

    def test_05_verify_independent_positive_and_negative(self) -> None:
        cand_dir = self.root / "proj" / "node_modules"
        cand_file = write_file_sized(cand_dir / "a.bin", 8192, b"C")
        age_tree(self.root, 72)

        manifest = self.tmp / "m.tsv"
        fbk_disk.write_frozen_manifest(
            str(manifest),
            [
                {
                    "tier": "T4",
                    "category": "node_modules",
                    "path": str(cand_dir),
                    "allocated_bytes": 8192,
                    "logical_bytes": 8192,
                    "file_count": 1,
                    "protection_check": "PASS",
                }
            ],
        )

        # Positive: completely independent retained dir
        good_ret = self.tmp / "good-final"
        write_file_sized(good_ret / "video.mp4", 4096, b"V")
        ok_res = fbk_disk.verify_retained_independence([str(good_ret)], [str(cand_dir)], {(os.lstat(cand_file).st_dev, os.lstat(cand_file).st_ino)})
        self.assertTrue(ok_res["passed"])

        # Negative 1: symlink inside retained dir
        sym_ret = self.tmp / "sym-final"
        sym_ret.mkdir()
        os.symlink(good_ret / "video.mp4", sym_ret / "link.mp4")
        self.assertFalse(fbk_disk.verify_retained_independence([str(sym_ret)], [str(cand_dir)], set())["passed"])

        # Negative 2: nlink > 1 inside retained dir
        hl_ret = self.tmp / "hl-final"
        hl_ret.mkdir()
        os.link(good_ret / "video.mp4", hl_ret / "copy.mp4")
        self.assertFalse(fbk_disk.verify_retained_independence([str(hl_ret)], [str(cand_dir)], set())["passed"])

        # Negative 3: shared inode with candidate blocks --apply (Fail-Closed exit 2)
        shared_ret = self.tmp / "shared-final"
        shared_ret.mkdir()
        os.link(cand_file, shared_ret / "shared.bin")
        blocked_apply = self.run_fbk(
            [
                "purge",
                "--from-manifest",
                str(manifest),
                "--root",
                str(self.root),
                "--verify-independent",
                str(shared_ret),
                "--apply",
                "--json",
            ]
        )
        self.assertEqual(blocked_apply.returncode, 2)
        bdata = json.loads(blocked_apply.stdout)
        self.assertFalse(bdata["assertions"]["assertions"]["5_retained_independence"]["passed"])
        self.assertTrue(cand_file.exists())

    def test_06_six_assertions_fail_closed_matrix(self) -> None:
        base_dir = self.root / "safe-job" / "build-oci"
        base_file = write_file_sized(base_dir / "layer.tar", 4096, b"L")
        age_tree(self.root, 72)

        def write_m(name: str, rows):
            mp = self.tmp / name
            fbk_disk.write_frozen_manifest(str(mp), rows)
            return mp

        # Assertion 1 fail: missing path
        m1 = write_m("m1.tsv", [{"tier": "T1", "category": "oci", "path": str(self.root / "missing-dir"), "allocated_bytes": 0, "logical_bytes": 0, "file_count": 0}])
        r1 = self.run_fbk(["purge", "--from-manifest", str(m1), "--root", str(self.root), "--apply", "--json"])
        self.assertEqual(r1.returncode, 2)
        self.assertFalse(json.loads(r1.stdout)["assertions"]["assertions"]["1_all_exist"]["passed"])

        # Assertion 2 fail: path overlap (parent + child) and symlink realpath overlap
        parent_job = self.root / "safe-job"
        m2 = write_m(
            "m2.tsv",
            [
                {"tier": "T1", "category": "oci", "path": str(parent_job), "allocated_bytes": 4096, "logical_bytes": 4096, "file_count": 1},
                {"tier": "T1", "category": "oci", "path": str(base_dir), "allocated_bytes": 4096, "logical_bytes": 4096, "file_count": 1},
            ],
        )
        r2 = self.run_fbk(["purge", "--from-manifest", str(m2), "--root", str(self.root), "--apply", "--json"])
        self.assertEqual(r2.returncode, 2)
        self.assertFalse(json.loads(r2.stdout)["assertions"]["assertions"]["2_zero_path_overlap"]["passed"])
        self.assertTrue(base_file.exists())

        sym_alias = self.root / "alias-to-safe-job"
        os.symlink(parent_job, sym_alias)
        m2b = write_m(
            "m2b.tsv",
            [
                {"tier": "T1", "category": "oci", "path": str(sym_alias / "build-oci"), "allocated_bytes": 4096, "logical_bytes": 4096, "file_count": 1},
                {"tier": "T1", "category": "oci", "path": str(base_dir), "allocated_bytes": 4096, "logical_bytes": 4096, "file_count": 1},
            ],
        )
        r2b = self.run_fbk(["purge", "--from-manifest", str(m2b), "--root", str(self.root), "--apply", "--json"])
        self.assertEqual(r2b.returncode, 2)
        self.assertFalse(json.loads(r2b.stdout)["assertions"]["assertions"]["2_zero_path_overlap"]["passed"])

        # Assertion 3 fail: hand-injected protected DONE path
        prot_dir = self.root / "DONE" / "build-oci"
        prot_file = write_file_sized(prot_dir / "keep.tar", 4096, b"K")
        age_tree(prot_dir, 72)
        m3 = write_m("m3.tsv", [{"tier": "T1", "category": "oci", "path": str(prot_dir), "allocated_bytes": 4096, "logical_bytes": 4096, "file_count": 1}])
        r3 = self.run_fbk(["purge", "--from-manifest", str(m3), "--root", str(self.root), "--apply", "--json"])
        self.assertEqual(r3.returncode, 2)
        self.assertFalse(json.loads(r3.stdout)["assertions"]["assertions"]["3_zero_protected_hits"]["passed"])
        self.assertTrue(prot_file.exists())

        # Assertion 4a fail: recently modified (within idle window)
        fresh_dir = self.root / "fresh-job" / "build-oci"
        fresh_file = write_file_sized(fresh_dir / "new.tar", 4096, b"N", hours_ago=0.1)
        m4a = write_m("m4a.tsv", [{"tier": "T1", "category": "oci", "path": str(fresh_dir), "allocated_bytes": 4096, "logical_bytes": 4096, "file_count": 1}])
        r4a = self.run_fbk(["purge", "--from-manifest", str(m4a), "--root", str(self.root), "--idle-hours", "24", "--apply", "--json"])
        self.assertEqual(r4a.returncode, 2)
        self.assertFalse(json.loads(r4a.stdout)["assertions"]["assertions"]["4_zero_active_handles_and_idle"]["passed"])
        self.assertTrue(fresh_file.exists())

        # Assertion 4b fail: live subprocess holding open file handle
        holder = subprocess.Popen(
            [sys.executable, "-c", "import sys,time; f=open(sys.argv[1],'rb'); print('READY',flush=True); time.sleep(30)", str(base_file)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            self.assertEqual(holder.stdout.readline().strip(), "READY")
            m4b = write_m("m4b.tsv", [{"tier": "T1", "category": "oci", "path": str(base_dir), "allocated_bytes": 4096, "logical_bytes": 4096, "file_count": 1}])
            r4b = self.run_fbk(["purge", "--from-manifest", str(m4b), "--root", str(self.root), "--apply", "--json"])
            self.assertEqual(r4b.returncode, 2)
            self.assertFalse(json.loads(r4b.stdout)["assertions"]["assertions"]["4_zero_active_handles_and_idle"]["passed"])
            self.assertTrue(base_file.exists())
        finally:
            holder.terminate()
            holder.wait(timeout=5)
            for pipe in (holder.stdout, holder.stderr):
                if pipe:
                    pipe.close()

    def test_07_readonly_child_and_readonly_parent_zero_boundary_escape(self) -> None:
        # Case A: read-only children inside target_real -> local chmod u+w succeeds and removes cleanly
        ro_inner = self.root / "ro-inner" / "node_modules"
        sub = ro_inner / "locked-sub"
        ro_file = write_file_sized(sub / "readonly.js", 4096, b"R")
        os.chmod(ro_file, 0o444)
        os.chmod(sub, 0o555)
        res_a = fbk_disk.safe_delete_target_no_parent_chmod(str(ro_inner), allowed_roots=[str(self.root)])
        self.assertEqual(res_a["status"], "deleted", res_a)
        self.assertFalse(ro_inner.exists())
        self.assertFalse(res_a["parent_chmod_attempted"])

        # Case B: read-only parent directory outside target_real -> contents emptied, parent stays 0o555!
        ro_parent = self.root / "ro-parent"
        target = ro_parent / "build-oci"
        inner_f = write_file_sized(target / "big.tar", 4096, b"P")
        os.chmod(inner_f, 0o444)
        os.chmod(ro_parent, 0o555)
        try:
            res_b = fbk_disk.safe_delete_target_no_parent_chmod(str(target), allowed_roots=[str(self.root)])
            parent_mode = stat.S_IMODE(os.lstat(ro_parent).st_mode)
            self.assertEqual(parent_mode, 0o555, "Parent directory permissions MUST NOT be modified!")
            self.assertFalse(res_b["parent_chmod_attempted"])
            self.assertFalse(inner_f.exists(), "Inner file should have been cleared")
            # On non-root macOS/POSIX, rmdir inside 0o555 parent raises PermissionError and leaves 0KB shell
            if os.geteuid() != 0:
                self.assertEqual(res_b["status"], "partial_readonly_parent_shell", res_b)
                self.assertTrue(target.exists())
                self.assertEqual(list(target.iterdir()), [])
                self.assertTrue(any("PermissionError" in e for e in res_b["errors"]))
        finally:
            os.chmod(ro_parent, 0o755)

    def test_08_batched_apply_recheck_active_skip_and_post_verify(self) -> None:
        # B1: oci, B2: build_bin, B4: node_modules
        oci_dir = self.root / "w" / "build-oci"
        bin_dir = self.root / "w" / "build" / "bin"
        nm_dir = self.root / "w" / "node_modules"
        write_file_sized(oci_dir / "img.tar", 16384, b"1")
        bin_file = write_file_sized(bin_dir / "tool", 8192, b"2")
        write_file_sized(nm_dir / "pkg" / "index.js", 4096, b"4")
        age_tree(self.root, 72)

        indep_dir = self.tmp / "deliverable"
        ret_file = write_file_sized(indep_dir / "REPORT.md", 1024, b"R")
        extra_ret = write_file_sized(self.tmp / "extra-keep.json", 512, b"{")

        manifest_items = [
            {"tier": "T4", "category": "node_modules", "path": str(nm_dir), "manifest_allocated_bytes": 4096},
            {"tier": "T2", "category": "build_bin", "path": str(bin_dir), "manifest_allocated_bytes": 8192},
            {"tier": "T1", "category": "oci", "path": str(oci_dir), "manifest_allocated_bytes": 16384},
        ]

        # Hook starts a live process holding B2's bin_file RIGHT BEFORE B2 executes
        holder_box = []
        batch_order = []

        def _hook(bname, _items):
            batch_order.append(bname)
            if bname == "B2_build_artifacts":
                p = subprocess.Popen(
                    [sys.executable, "-c", "import sys,time; f=open(sys.argv[1],'rb'); print('OPEN',flush=True); time.sleep(30)", str(bin_file)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                holder_box.append(p)
                assert p.stdout.readline().strip() == "OPEN"

        report_file = self.tmp / "purge-report.json"
        try:
            prot = fbk_disk.ProtectionEngine(scan_roots=[str(self.root)])
            rc, payload = fbk_disk.execute_purge_manifest(
                manifest_items=manifest_items,
                protection=prot,
                idle_hours=24.0,
                independent_dirs=[str(indep_dir)],
                retained_paths=[str(extra_ret)],
                allowed_roots=[str(self.root)],
                apply=True,
                report_out=str(report_file),
                state_dir=self.state_dir,
                before_batch_hook=_hook,
            )
            self.assertEqual(rc, 0, payload["errors"])
            self.assertEqual(batch_order, ["B1_heavy_blobs_caches", "B2_build_artifacts", "B4_many_small_files"])
            # B1 & B4 deleted; B2 skipped due to newly active handle without killing process
            self.assertFalse(oci_dir.exists())
            self.assertFalse(nm_dir.exists())
            self.assertTrue(bin_file.exists())
            self.assertEqual(len(holder_box), 1)
            self.assertIsNone(holder_box[0].poll(), "Process MUST NOT be killed")
            self.assertTrue(any(s["status"] == "skipped_newly_active" and s["path"] == str(bin_dir) for s in payload["skipped"]))
            # Post-apply forward-read verification passed and report saved
            self.assertTrue(payload["post_verify"]["passed"])
            self.assertEqual(payload["post_verify"]["summary"], "2/2 PASS")
            self.assertTrue(report_file.is_file())
            self.assertIn("df_avail_delta_bytes", payload["volume_reclaim"])
            self.assertTrue(ret_file.exists())
        finally:
            for p in holder_box:
                p.terminate()
                p.wait(timeout=5)
                for pipe in (p.stdout, p.stderr):
                    if pipe:
                        pipe.close()

    def test_09_slim_and_doctor_enhancements(self) -> None:
        # Build a git repo with an idle worktree holding a protected node_modules and an unprotected .next/cache
        repo = self.root / "app"
        repo.mkdir(parents=True)
        run_cmd(["git", "init", "-b", "main", str(repo)])
        run_cmd(["git", "-C", str(repo), "config", "user.email", "test@example.com"])
        run_cmd(["git", "-C", str(repo), "config", "user.name", "Test"])
        (repo / "README.md").write_text("root\n", encoding="utf-8")
        old_ts = f"{int(time.time()) - 30 * 86400} +0000"
        git_env = {"GIT_AUTHOR_DATE": old_ts, "GIT_COMMITTER_DATE": old_ts}
        run_cmd(["git", "-C", str(repo), "add", "README.md"], env=git_env)
        run_cmd(["git", "-C", str(repo), "commit", "-m", "init"], env=git_env)

        wt = self.root / "wt-idle"
        run_cmd(["git", "-C", str(repo), "worktree", "add", "-b", "feat/idle", str(wt)])
        kept_nm = wt / "node_modules"
        nm_file = write_file_sized(kept_nm / "pkg.js", 4096, b"N", hours_ago=240)
        next_cache = wt / ".next" / "cache"
        write_file_sized(next_cache / "pack.bin", 4096, b"C", hours_ago=240)
        age_tree(wt, 240)
        # Age git worktree admin metadata (including reflog timestamp inside logs/HEAD) so fbk considers it idle
        gd_raw = (wt / ".git").read_text(encoding="utf-8").strip().split("gitdir:", 1)[1].strip()
        gd_path = Path(gd_raw)
        log_head = gd_path / "logs" / "HEAD"
        if log_head.is_file():
            import re as _re
            old_epoch = int(time.time() - 240 * 3600)
            txt = log_head.read_text(encoding="utf-8", errors="replace")
            txt = _re.sub(r"> (\d+) ([+-]\d{4})\t", f"> {old_epoch} \\2\t", txt)
            log_head.write_text(txt, encoding="utf-8")
        age_tree(gd_path, 240)

        # Protect node_modules via inode manifest
        pm = self.tmp / "slim-protect.tsv"
        st = os.lstat(nm_file)
        pm.write_text(f"{st.st_dev}\t{st.st_ino}\t<REDACTED>\n", encoding="utf-8")

        ret_dir = self.tmp / "slim-retained"
        write_file_sized(ret_dir / "keep.txt", 256, b"K")

        slim_res = self.run_fbk(
            [
                "slim",
                "--root",
                str(self.root),
                "--protect-manifest",
                str(pm),
                "--verify-independent",
                str(ret_dir),
                "--verify-retained",
                str(ret_dir / "keep.txt"),
                "--apply",
                "--format",
                "json",
            ]
        )
        self.assertEqual(slim_res.returncode, 0, slim_res.stderr or slim_res.stdout)
        sd = json.loads(slim_res.stdout)
        self.assertTrue(nm_file.exists(), "Protected node_modules must survive slim")
        self.assertFalse((wt / ".next").exists(), "Unprotected .next cache should be slimmed")
        self.assertIn("dedup_summary", sd)
        self.assertIn("df_before", sd)
        self.assertIn("df_after", sd)
        self.assertTrue(sd["post_verify"]["passed"])
        self.assertEqual(sd["post_verify"]["summary"], "2/2 PASS")

        # Doctor detects heavy intermediate artifacts and emits qa_artifact_separation + volume_health
        write_file_sized(self.root / "ATTEMPT-01" / "overlay.tar", 4096, b"O")
        doc_res = self.run_fbk(["doctor", "--root", str(self.root), "--no-evolve", "--format", "json"])
        self.assertEqual(doc_res.returncode, 0, doc_res.stderr or doc_res.stdout)
        dd = json.loads(doc_res.stdout)
        tip_ids = {t["id"] for t in dd.get("space_saving_tips", [])}
        self.assertIn("qa_artifact_separation", tip_ids)
        self.assertIn("volume_health", dd)
        self.assertTrue(dd["volume_health"]["df"]["ok"])


if __name__ == "__main__":
    unittest.main()
