"""Sample the native Linux renderer and the host NVIDIA GPU."""
# SPDX-License-Identifier: MIT
import os
from pathlib import Path
import time

from host_probe import HostProbe


def read_process(pid):
    directory = Path('/proc') / str(pid)
    # The process name can contain whitespace and parentheses. Fields after it
    # start at stat field 3 (state), so utime, stime and starttime have offsets 11, 12 and 19.
    stat = (directory / 'stat').read_text(encoding='utf-8', errors='replace')
    fields = stat.rpartition(')')[2].split()
    if len(fields) < 22 or fields[0] in {'X', 'Z'}:
        raise OSError('Runtime process has exited or its counters are unavailable')
    clock_ticks = os.sysconf('SC_CLK_TCK')
    return {'pid': pid, 'executable': os.readlink(directory / 'exe'),
            'startTimeTicks': int(fields[19]),
            'cpuSeconds': (int(fields[11]) + int(fields[12])) / clock_ticks,
            'memoryWorkingSetBytes': int(fields[21]) * os.sysconf('SC_PAGE_SIZE'),
            'memoryPrivateBytes': None}  # Linux RSS has no Win32 private-commit equivalent.


class LinuxProbe(HostProbe):
    def __init__(self, runtime_pid):
        if not isinstance(runtime_pid, int) or isinstance(runtime_pid, bool) or runtime_pid <= 0:
            raise ValueError('A positive --runtime-pid is required for native Linux observations')
        super().__init__()
        self.pid = runtime_pid
        self.start_time = read_process(runtime_pid)['startTimeTicks']
        self.previous_cpu = None

    def reset_interval(self):
        self.previous_cpu = None

    def process(self):
        identity = {'backend': 'native-linux', 'pid': self.pid,
                    'scope': 'LÖVR process, including loaded CloudXR shared libraries'}
        try:
            counters = read_process(self.pid)
            if self.start_time != counters['startTimeTicks']:
                raise OSError('Runtime PID was reused; refusing a different process')
        except (OSError, ValueError) as error:
            self.reset_interval()
            return {**identity, 'available': False, 'reason': str(error)[:1000]}

        now = time.monotonic()
        interval, cpu_percent = None, None
        reason = 'First process sample; waiting for the next CPU counter'
        if self.previous_cpu is not None:
            previous_time, previous_cpu = self.previous_cpu
            interval = now - previous_time
            if interval > 0 and counters['cpuSeconds'] >= previous_cpu:
                cpu_percent = 100 * (counters['cpuSeconds'] - previous_cpu) / interval
                reason = None
            else:
                reason = 'Process CPU counter or monotonic clock reset; starting a new interval'
        self.previous_cpu = now, counters['cpuSeconds']
        return {**identity, 'available': True, 'executable': counters['executable'],
                'metrics': {'cpuPercent': cpu_percent, 'cpuIntervalSeconds': interval, 'cpuReason': reason,
                            'memoryWorkingSetBytes': counters['memoryWorkingSetBytes'], 'memoryPrivateBytes': None},
                'counters': counters}

    def sample(self):
        begin = time.monotonic()
        result = super().sample()
        result.update(probeBackend='native-linux', process=self.process(),
                      probeDurationMs=(time.monotonic() - begin) * 1000)
        return result
