"""Do not treat a transient CloudXR signaling listener as completed SDK startup."""
# SPDX-License-Identifier: MIT
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from run_measurements import wait_runtime


class RuntimeStartupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.engine = Path(self.temp.name) / 'cxr_server.log'
        self.output = Path(self.temp.name) / 'runtime.log'
        self.output.write_text('logFile: ' + str(self.engine) + '\n', encoding='utf-8')
        self.engine.write_text('Starting server\n', encoding='utf-8')
        self.process = Mock()
        self.process.poll.return_value = None

    def tearDown(self):
        self.temp.cleanup()

    def test_transient_port_must_wait_for_completed_sdk_initialization(self):
        def ready(_):
            self.engine.write_text('Runtime is now running and accepting connections\n', encoding='utf-8')
        with patch('run_measurements.port_open', return_value=True), \
                patch('run_measurements.time.sleep', side_effect=ready) as sleep:
            result = wait_runtime(self.process, 49100, self.output)
        self.assertEqual(result, self.engine)
        sleep.assert_called_once()

    def test_sdk_start_failure_is_not_hidden_by_a_listening_port(self):
        self.engine.write_text('The NVIDIA(TM) CloudXR(TM) Runtime service has failed to start.\n', encoding='utf-8')
        with patch('run_measurements.port_open', return_value=True), self.assertRaisesRegex(ValueError, 'startup failed'):
            wait_runtime(self.process, 49100, self.output)


if __name__ == '__main__':
    unittest.main()
