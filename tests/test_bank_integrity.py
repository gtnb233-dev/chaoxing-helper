"""Offline bank safety cases. All collections, mirror and locks are disposable."""
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from api import bank_store as bank


class BankIntegrityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bank = self.root / "test-bank"
        self.bank.mkdir()
        self.source = self.root / "source"
        self.source.mkdir()
        self.incoming = self.source / "answers.json"
        self.dest = self.bank / "answers.json"
        self.store = bank.BankStore(str(self.bank), project_root=str(self.root))
        self.put(self.dest, {"questions": {"Alpha": "A"}})

    @staticmethod
    def put(path, data):
        path.write_text(json.dumps(data), encoding="utf-8")

    def merge(self, source=None, overwrite=False):
        return self.store.merge_external_bank(str(source or self.incoming), overwrite=overwrite)

    def test_overwrite_policy_and_repeat(self):
        for mode in ("direct", "combined", "directory", "legacy"):
            with self.subTest(mode=mode):
                self.put(self.dest, {"questions": {"Alpha": "A"}})
                answers = {"Alpha.": "B", "Beta": "C"}
                data = {"questions": answers}
                if mode == "combined":
                    data = {"video_answers": data}
                if mode == "legacy":
                    data = answers
                self.put(self.incoming, data)
                source = self.source if mode == "directory" else self.incoming
                self.assertEqual(self.merge(source)["video"], 1)
                self.assertEqual(json.loads(self.dest.read_bytes())["questions"], {"Alpha": "A", "Beta": "C"})
                self.assertEqual(self.merge(source, True)["video"], 1)
                self.assertEqual(json.loads(self.dest.read_bytes())["questions"], {"Alpha": "B", "Beta": "C"})
                before = self.dest.read_bytes()
                self.assertEqual(self.merge(source, True)["video"], 0)
                self.assertEqual(self.dest.read_bytes(), before)

    def test_invalid_dest_is_never_initialized(self):
        self.put(self.incoming, {"questions": {"Beta": "C"}})
        for broken in (b"{", b"[]", b"null", b'{"questions":[]}', b'{"questions":{"x":[]}}', b"\xff"):
            with self.subTest(broken=broken):
                self.dest.write_bytes(broken)
                with self.assertRaisesRegex(ValueError, "answers.json"):
                    self.merge()
                self.assertEqual(self.dest.read_bytes(), broken)
                self.assertFalse(list(self.bank.glob("*.lock")))

    def test_invalid_later_source_prevents_all_writes(self):
        self.put(self.source / "quiz_answers.json", {"by_id": {"7": "A"}})
        self.put(self.incoming, {"video_answers": {"questions": False}})
        with self.assertRaisesRegex(ValueError, "questions"):
            self.merge(self.source)
        self.assertFalse((self.bank / "quiz_answers.json").exists())

    def test_contended_output_is_not_stolen_and_retry_works(self):
        self.put(self.source / "quiz_answers.json", {"by_id": {"7": "A"}})
        self.put(self.incoming, {"questions": {"Beta": "C"}})
        before = self.dest.read_bytes()
        held = self.bank / "quiz_answers.json.lock"
        held.write_bytes(b"external writer")
        os.utime(held, (1000, 1000))
        with patch.object(bank.time, "monotonic", side_effect=range(0, 1000, 50)):
            with self.assertRaises(TimeoutError):
                self.merge(self.source)
        self.assertEqual(held.read_bytes(), b"external writer")
        self.assertEqual(self.dest.read_bytes(), before)
        self.assertFalse((self.bank / "quiz_answers.json").exists())
        held.unlink()
        self.assertEqual(self.merge(self.source), {"exam": 0, "quiz": 1, "video": 1})
        self.assertFalse(list(self.bank.glob("*.lock")))

    def test_replace_failure_preserves_old_file(self):
        self.put(self.incoming, {"questions": {"Beta": "C"}})
        old = self.dest.read_bytes()
        with patch.object(bank.os, "replace", side_effect=PermissionError), patch.object(bank.time, "sleep"):
            with self.assertRaises(PermissionError):
                self.merge()
        self.assertEqual(self.dest.read_bytes(), old)
        self.assertFalse(list(self.bank.glob("*.tmp")))

    def test_failed_sync_never_replaces_good_file(self):
        self.put(self.incoming, {"questions": {"Beta": "C"}})
        old = self.dest.read_bytes()
        with patch.object(bank.os, "fsync", side_effect=OSError("sync failed")):
            with self.assertRaisesRegex(OSError, "sync failed"):
                self.merge()
        self.assertEqual(self.dest.read_bytes(), old)
        self.assertFalse(list(self.bank.glob("*.tmp")))
        self.assertFalse(list(self.bank.glob("*.lock")))

    def test_same_process_contention_also_times_out(self):
        def attempt():
            with bank._interprocess_lock(str(self.dest), timeout=1):
                self.fail("concurrent writer entered")

        with ThreadPoolExecutor(1) as pool:
            with bank._interprocess_lock(str(self.dest)):
                with self.assertRaisesRegex(TimeoutError, "线程锁"):
                    pool.submit(attempt).result(timeout=4)
                self.assertTrue((self.bank / "answers.json.lock").is_file())
        self.assertFalse((self.bank / "answers.json.lock").exists())

    def test_mirror_retains_existing_normalized_answer(self):
        mirror = self.root / "mirror"
        mirror.mkdir()
        self.put(mirror / "answers.json", {"Beta.": "OLD"})
        self.store = bank.BankStore(str(self.bank), mirror_dir=str(mirror), project_root=str(self.root))
        self.put(self.incoming, {"questions": {"Beta": "NEW"}})
        self.merge()
        self.assertEqual(json.loads((mirror / "answers.json").read_bytes())["questions"],
                         {"Alpha": "A", "Beta.": "OLD"})

    def test_simultaneous_imports_update_one_index(self):
        files = [self.source / f"{i}.json" for i in range(4)]
        for i, path in enumerate(files):
            self.put(path, {"questions": {f"Item{i}": "B"}})
        with ThreadPoolExecutor(4) as pool:
            result = list(pool.map(self.merge, files))
        self.assertEqual(sum(r["video"] for r in result), 4)
        final = json.loads(self.dest.read_bytes())["questions"]
        self.assertEqual(len(final), 5)
        index = json.loads(Path(self.store.merged_path).read_bytes())["video_answers"]["questions"]
        self.assertEqual(index, final)

    def test_new_bank_bulk_and_idempotent_import(self):
        entries = {f"Row{i}": str(i) for i in range(512)}
        entries["Row512"] = {"answer": "F"}
        self.put(self.incoming, {"questions": entries})
        self.store = bank.BankStore(str(self.root / "empty"), project_root=str(self.root))
        with patch.object(bank, "_atomic_write_json", wraps=bank._atomic_write_json) as write:
            self.assertEqual(self.merge()["video"], 513)
            self.assertEqual(sum(call.args[0] == self.store.video_path for call in write.call_args_list), 1)
        self.assertEqual(self.merge(overwrite=True)["video"], 0)


if __name__ == "__main__":
    unittest.main()
