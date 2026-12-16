import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.r9_mixed_load import CapacityLimit, run_mixed_profile


class R9MixedLoadTests(unittest.IsolatedAsyncioTestCase):
    def test_two_rounds_keep_one_job_per_destination_and_recover_lease(self):
        # Peak RSS includes previous tests for the lifetime of the process.
        # Measure the profile with its own interpreter and the default limit.
        completed = subprocess.run(
            [
                sys.executable, "-c",
                "import asyncio, json\n"
                "from scripts.r9_mixed_load import run_mixed_profile\n"
                "print(json.dumps(asyncio.run(run_mixed_profile(4, rounds=2, seed=7))))",
            ],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        self.assertGreater(result["peak_rss_bytes"], 0)
        self.assertLessEqual(result["peak_rss_bytes"], 256 * 1024 * 1024)
        self.assertTrue(result["synthetic"])
        self.assertEqual(result["network_requests"], 0)
        self.assertEqual(result["destinations"], 4)
        self.assertEqual(result["rounds"], 2)
        self.assertEqual(result["distinct_logins"], 1)
        self.assertEqual(result["shared_observations"], 2)
        self.assertEqual(result["jobs_total"], 4)
        self.assertEqual(result["jobs_done"], 4)
        self.assertEqual(result["jobs_pending"], 0)
        self.assertEqual(result["jobs_leased"], 0)
        self.assertEqual(result["jobs_failed"], 0)
        self.assertEqual(result["max_revision"], 2)
        self.assertTrue(result["lease_reclaimed"])
        self.assertFalse(result["stale_ack_accepted"])
        self.assertEqual(result["integrity"], "ok")
        self.assertEqual(result["backup_integrity"], "ok")
        self.assertGreater(result["backup_restored_tables"], 0)
        self.assertGreaterEqual(result["queue_latency_ms"]["p95_ms"], 0)
        self.assertGreaterEqual(result["process_cpu_seconds"], 0)

    async def test_rejects_active_workspace_path_and_resource_exhaustion(self):
        # Каталог заведомо вне системного временного: нагрузка обязана отказать.
        with self.assertRaises(ValueError):
            await run_mixed_profile(4, temp_root=Path(tempfile.gettempdir()).parent)
        with self.assertRaises(CapacityLimit):
            await run_mixed_profile(4, max_rss_bytes=1)
        with self.assertRaises(ValueError):
            await run_mixed_profile(0)
        with self.assertRaises(ValueError):
            await run_mixed_profile(4, rounds=1)


if __name__ == "__main__":
    unittest.main()
