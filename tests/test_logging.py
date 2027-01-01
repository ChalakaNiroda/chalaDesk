import logging
import os
import time
import unittest
from pathlib import Path

from paperdesk.util import SafeRotatingFileHandler


class TestSafeRotatingFileHandler(unittest.TestCase):
    def test_rollover_failure_does_not_raise_and_recovers(self):
        tmp = Path(__file__).resolve().parent.parent / "runtime" / "test_logs"
        tmp.mkdir(parents=True, exist_ok=True)
        path = tmp / "rotate.log"
        for p in list(tmp.glob("rotate.log*")):
            p.unlink(missing_ok=True)
        holder = open(path, "ab")
        holder.write(b"x" * 150)
        holder.flush()
        handler = SafeRotatingFileHandler(path, maxBytes=100, backupCount=1, encoding="utf-8", retry_seconds=0.05)
        rec = logging.LogRecord("t", logging.INFO, __file__, 1, "hello %s", ("world",), None)
        # While the file is held, rotation must fail silently and writes continue.
        for _ in range(3):
            handler.emit(rec)
        self.assertGreater(path.stat().st_size, 150)
        holder.close()
        time.sleep(0.08)
        handler.emit(rec)
        handler.close()
        self.assertTrue(os.path.exists(str(path) + ".1"))
        for p in list(tmp.glob("rotate.log*")):
            p.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
