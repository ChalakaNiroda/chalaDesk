import os
import shutil
import unittest
import uuid
from pathlib import Path

from chaladesk.lockfile import DeskLock

ROOT = Path(__file__).resolve().parent.parent


class TestDeskLock(unittest.TestCase):
    def setUp(self):
        self.dir = ROOT / "runtime" / f"lock-{uuid.uuid4().hex[:8]}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "desk.lock"

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_second_acquire_fails_until_released(self):
        first, second = DeskLock(self.path), DeskLock(self.path)
        self.assertTrue(first.acquire())
        self.assertFalse(second.acquire())
        first.release()
        self.assertTrue(second.acquire())
        second.release()

    def test_lock_records_owner_pid(self):
        lock = DeskLock(self.path)
        self.assertTrue(lock.acquire())
        self.assertEqual(lock.pid, os.getpid())
        self.assertTrue(self.path.exists())
        lock.release()

    def test_context_manager(self):
        with DeskLock(self.path) as lock:
            self.assertTrue(lock.acquired)
            with self.assertRaises(RuntimeError):
                with DeskLock(self.path):
                    pass
        self.assertTrue(DeskLock(self.path).acquire())

    def test_release_is_idempotent(self):
        lock = DeskLock(self.path)
        lock.acquire()
        lock.release()
        lock.release()  # must not raise
        self.assertFalse(lock.acquired)


if __name__ == "__main__":
    unittest.main()
