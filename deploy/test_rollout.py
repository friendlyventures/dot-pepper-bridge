"""Offline regression checks for the host-side transaction, without Docker access."""
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock


class Rollout(unittest.TestCase):
    def setUp(self):
        loader = importlib.machinery.SourceFileLoader("updater", str(Path(__file__).with_name("yeet-update")))
        self.u = u = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(u)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(temp.name)
        u.run = Mock()
        u.apply = Mock()
        self.old = "sha256:" + "a" * 64
        self.new = "sha256:" + "b" * 64
        u.inspect = Mock(return_value=[self.new, "running", "unhealthy", "unused"])
        u.save(pending=dict(previous=self.old, candidate=self.new, manifest="original"))

    def test_restart_during_upgrade_restores_and_quarantines_before_any_pull(self):
        self.u.update()
        self.u.run.assert_not_called()
        self.u.apply.assert_called_once_with("original", self.old)
        self.assertEqual(self.u.json.loads(self.u.STATE.read_text()), {"rejected": self.new})

    def test_interrupted_recovery_keeps_previous_worker_and_rechecks_health(self):
        self.u.inspect.return_value[0] = self.old
        self.u.wait_healthy = Mock(side_effect=RuntimeError("offline"))
        with self.assertRaises(RuntimeError):
            self.u.update()
        self.u.apply.assert_not_called()
        self.assertIn("pending", self.u.json.loads(self.u.STATE.read_text()))
        self.u.wait_healthy.side_effect = None
        self.u.update()
        self.u.apply.assert_not_called()
        self.assertEqual(self.u.json.loads(self.u.STATE.read_text()), {"rejected": self.new})


if __name__ == "__main__":
    unittest.main()
