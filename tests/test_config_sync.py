import pathlib
import subprocess
import sys
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
FS = pathlib.Path(__file__).resolve().parents[2] / "opencreator-fs"
SYNC = REPO / "tools" / "sync_configs.py"


class ConfigSyncTest(unittest.TestCase):
    def test_tunnel_configs_match_opencreator_fs(self):
        if not FS.is_dir():
            self.skipTest("opencreator-fs is not checked out next to opencreator-tunnel")
        result = subprocess.run(
            [sys.executable, str(SYNC), "--check", str(FS)],
            cwd=REPO, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0,
                         "tunnel configs differ from opencreator-fs; run "
                         "python3 tools/sync_configs.py\n"
                         + result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
