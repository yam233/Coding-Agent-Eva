import subprocess
import unittest
from unittest.mock import patch

from harness.runtime.openhands_runtime import ensure_container_removed


class ContainerCleanupTests(unittest.TestCase):
    def test_missing_container_is_success(self):
        with patch('harness.runtime.openhands_runtime.subprocess.run', return_value=subprocess.CompletedProcess([], 0, '', '')):
            ensure_container_removed('a' * 64)

    def test_failed_docker_query_is_not_treated_as_absent_container(self):
        with patch('harness.runtime.openhands_runtime.subprocess.run', return_value=subprocess.CompletedProcess([], 1, '', 'daemon unavailable')):
            with self.assertRaises(RuntimeError):
                ensure_container_removed('a' * 64)

    def test_removes_only_this_runs_remaining_container(self):
        container_id = 'a' * 64
        results = [
            subprocess.CompletedProcess([], 0, container_id + '\n', ''),
            subprocess.CompletedProcess([], 0, container_id + '\n', ''),
            subprocess.CompletedProcess([], 0, '', ''),
        ]
        with patch('harness.runtime.openhands_runtime.subprocess.run', side_effect=results) as run:
            ensure_container_removed(container_id)
        self.assertEqual(run.call_args_list[1].args[0], ['docker', 'rm', '-f', container_id])

    def test_failed_removal_fails_the_check(self):
        container_id = 'a' * 64
        results = [
            subprocess.CompletedProcess([], 0, container_id + '\n', ''),
            subprocess.CompletedProcess([], 1, '', 'cannot remove'),
            subprocess.CompletedProcess([], 0, container_id + '\n', ''),
        ]
        with patch('harness.runtime.openhands_runtime.subprocess.run', side_effect=results):
            with self.assertRaises(RuntimeError):
                ensure_container_removed(container_id, timeout=0)

    def test_docker_auto_remove_race_is_success_when_container_is_gone(self):
        container_id = 'a' * 64
        results = [
            subprocess.CompletedProcess([], 0, container_id + '\n', ''),
            subprocess.CompletedProcess([], 1, '', 'removal is already in progress'),
            subprocess.CompletedProcess([], 0, '', ''),
        ]
        with patch('harness.runtime.openhands_runtime.subprocess.run', side_effect=results):
            ensure_container_removed(container_id)

    def test_waits_for_eventual_auto_removal(self):
        container_id = 'a' * 64
        results = [
            subprocess.CompletedProcess([], 0, container_id + '\n', ''),
            subprocess.CompletedProcess([], 1, '', 'removal is already in progress'),
            subprocess.CompletedProcess([], 0, container_id + '\n', ''),
            subprocess.CompletedProcess([], 0, '', ''),
        ]
        with patch('harness.runtime.openhands_runtime.subprocess.run', side_effect=results), patch('harness.runtime.openhands_runtime.time.sleep'):
            ensure_container_removed(container_id)
