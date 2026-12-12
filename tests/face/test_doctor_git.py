import subprocess
import unittest
from unittest.mock import patch

from tz.daemon.checks import EnvError, check_git


@patch('tz.daemon.checks.shutil.which', return_value='/usr/bin/git')
class DoctorGit(unittest.TestCase):
    def test_cold_version_probe(self, which):
        def cold(argv, *, timeout, **kwargs):
            if timeout < 3:
                raise subprocess.TimeoutExpired(argv, timeout)
            return subprocess.CompletedProcess(argv, 0, stdout='git version 2.47.3\n')

        with patch('subprocess.run', side_effect=cold):
            self.assertEqual(check_git(), 'git version 2.47.3')

    def test_failed_probes_still_fail(self, which):
        with patch('subprocess.run', side_effect=subprocess.TimeoutExpired('git', 10)):
            with self.assertRaisesRegex(EnvError, 'timed out'):
                check_git()
        for rc, text, reason in [(1, 'git version 2.47', 'exit 1'), (0, 'git version 2.4.0', 'too old')]:
            with patch('subprocess.run', return_value=subprocess.CompletedProcess([], rc, stdout=text)):
                with self.assertRaisesRegex(EnvError, reason):
                    check_git()
