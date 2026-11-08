"""Real Linux subprocess tests; no Docker, model or paid API."""

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.wildclawbench import agent_supervisor

SCRIPT = Path(agent_supervisor.__file__)


class AgentSupervisorTests(unittest.TestCase):
    def test_identity_requires_root_both_positive_ids_and_no_new_privileges(self):
        for uid, gid, owner in ((0, 10000, 0), (10000, None, 0), (None, 10000, 0),
                                (10000, -1, 0), (True, 10000, 0), (10000, 10000, 10000)):
            with self.subTest(uid=uid, gid=gid, owner=owner), \
                    patch.object(agent_supervisor.os, 'geteuid', return_value=owner), \
                    patch.object(agent_supervisor.subprocess, 'Popen') as child:
                with self.assertRaises(ValueError):
                    agent_supervisor.supervise(['ignored'], 1, Path('/unused'), uid=uid, gid=gid)
                child.assert_not_called()
        with patch.object(agent_supervisor.os, 'geteuid', return_value=0), \
                patch.object(Path, 'read_text', return_value='NoNewPrivs:\t0\n'), \
                patch.object(agent_supervisor.subprocess, 'Popen') as child:
            with self.assertRaisesRegex(ValueError, 'no-new-privileges'):
                agent_supervisor.supervise(['ignored'], 1, Path('/unused'), uid=10000, gid=10000)
            child.assert_not_called()

    def test_identity_is_passed_only_to_child_and_saved_with_quiescence(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(agent_supervisor.os, 'geteuid', return_value=0), \
                patch.object(Path, 'read_text', return_value='NoNewPrivs:\t1\n'), \
                patch.object(agent_supervisor.ctypes, 'CDLL') as libc, \
                patch.object(agent_supervisor.subprocess, 'Popen') as start, \
                patch.object(agent_supervisor, 'stop_children', return_value={'quiescent': True, 'surviving_writers': []}):
            libc.return_value.prctl.return_value = 0
            start.return_value.poll.return_value = 0
            start.return_value.pid = 123
            evidence = Path(temporary) / 'evidence.json'
            self.assertEqual(agent_supervisor.supervise(['agent'], 1, evidence, uid=10000, gid=10000), 0)
            start.assert_called_once_with(['agent'], start_new_session=True, user=10000, group=10000, extra_groups=[])
            with evidence.open() as stream:
                saved = json.load(stream)
            self.assertEqual(saved['agent_identity']['supervisor_uid'], 0)
            self.assertEqual(saved['agent_identity']['uid'], 10000)
            self.assertTrue(saved['quiescent'])

    def run_supervisor(self, source, directory, timeout=0.3):
        evidence = directory / "evidence.json"
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--timeout",
                str(timeout),
                "--evidence",
                str(evidence),
                "--",
                sys.executable,
                "-c",
                source,
            ],
            capture_output=True,
            text=True,
            timeout=8,
        )
        return result, json.loads(evidence.read_text())

    def test_deadline_stops_detached_writer(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            target = directory / "late.txt"
            writer = f'import time;time.sleep(.8);open({str(target)!r},"w").write("late")'
            source = (
                "import subprocess,sys,time;"
                f'subprocess.Popen([sys.executable,"-c",{writer!r}],start_new_session=True);time.sleep(5)'
            )
            result, evidence = self.run_supervisor(source, directory)
            time.sleep(0.8)
            self.assertEqual(result.returncode, 124, result.stderr)
            self.assertTrue(evidence["quiescent"])
            self.assertFalse(target.exists())

    def test_normal_exit_stops_background_children_but_not_unrelated_service(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            target = directory / "late.txt"
            service = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(10)"])
            try:
                writer = f'import time;time.sleep(.8);open({str(target)!r},"w").write("late")'
                source = (
                    "import subprocess,sys;"
                    f'subprocess.Popen([sys.executable,"-c",{writer!r}],start_new_session=True);print("agent done")'
                )
                result, evidence = self.run_supervisor(source, directory, timeout=3)
                time.sleep(0.8)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("agent done", result.stdout)
                self.assertTrue(evidence["quiescent"])
                self.assertFalse(target.exists())
                self.assertIsNone(service.poll())
            finally:
                service.terminate()
                service.wait(timeout=3)


if __name__ == "__main__":
    unittest.main()
