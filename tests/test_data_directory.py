"""Verify that service launches preserve a relative QQBot data directory."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]

WORKER = """
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(sys.argv[1]) / "scripts"))
import qq_common as common
import qq_services as services

print(json.dumps({
    "cwd": str(Path.cwd()),
    "data": str(common.DATA_ROOT.resolve()),
    "token": services.ensure_ui_token(),
    "owner": common.load_app_config()["owner_qq"],
    "inherited": os.environ.get("QQBOT_TEST_PARENT_ENV"),
}))
"""

LAUNCHER = """
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

repo, workers, kind = sys.argv[1:]
sys.path.insert(0, repo)
import container_entrypoint as entrypoint

worker_args = [repo]
if kind == "native":
    processes = []
    real_popen = subprocess.Popen

    def remember_process(*args, **kwargs):
        child = real_popen(*args, **kwargs)
        processes.append(child)
        return child

    with patch.object(entrypoint.C, "SCRIPTS_DIR", workers):
        with patch.object(subprocess, "Popen", side_effect=remember_process):
            entrypoint.S._spawn("probe.py", worker_args, "probe.log")
    child, = processes
else:
    supervisor = entrypoint.Supervisor()
    with patch.object(entrypoint, "SCRIPTS", Path(workers)):
        supervisor.start("probe", "probe.py", worker_args)
    child = supervisor.children["probe"]

with child:
    try:
        raise SystemExit(child.wait(timeout=10))
    except subprocess.TimeoutExpired:
        child.kill()
        raise
"""


class DataDirectoryTests(unittest.TestCase):
    def test_services_share_launcher_data_directory(self):
        for kind in ("native", "supervisor"):
            with self.subTest(launcher=kind), tempfile.TemporaryDirectory() as folder:
                root = Path(folder).resolve()
                launcher = root / "launcher"
                workers = root / "worker scripts"
                data = launcher / "机器人 data"
                data.mkdir(parents=True)
                workers.mkdir()
                (workers / "probe.py").write_text(WORKER, encoding="utf-8")
                token = "test-ui-token-already-in-data-directory"
                (data / "ui_token").write_text(token, encoding="utf-8")
                (data / "app_config.json").write_text(
                    json.dumps({"owner_qq": "10001"}), encoding="utf-8")
                env = {key: value for key, value in os.environ.items()
                       if not key.startswith("QQBOT_")}
                env.update(QQBOT_DATA_DIR=data.name, QQBOT_TEST_PARENT_ENV="kept",
                           PYTHONIOENCODING="utf-8")
                result = subprocess.run(
                    [sys.executable, "-c", LAUNCHER, str(ROOT), str(workers), kind],
                    cwd=launcher, env=env, capture_output=True, encoding="utf-8",
                    timeout=20,
                )
                log = data / "logs" / "probe.log"
                output = log.read_text(encoding="utf-8") if log.is_file() else ""
                self.assertEqual(result.returncode, 0, result.stderr + output)
                observed = json.loads(output)
                self.assertEqual(observed["cwd"], str(workers))
                self.assertEqual(observed["data"], str(data))
                self.assertEqual(observed["token"], token)
                self.assertEqual(observed["owner"], "10001")
                self.assertEqual(observed["inherited"], "kept")
                self.assertFalse((workers / data.name).exists())


if __name__ == "__main__":
    unittest.main()
