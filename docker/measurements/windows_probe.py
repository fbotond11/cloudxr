"""Native Windows LÖVR counters, using the same GPU/VPN and export contracts."""
# SPDX-License-Identifier: MIT
import ctypes
from ctypes import wintypes
import os
import shutil
import time

from host_probe import HostProbe


def read_process(pid):
    """Read one process with user-level Win32 calls; never substitute machine totals."""
    if os.name != 'nt':
        raise OSError('Native process observations require Windows')

    class MemoryCounters(ctypes.Structure):
        _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD),
                    *[(name, ctypes.c_size_t) for name in [
                        'PeakWorkingSetSize', 'WorkingSetSize', 'QuotaPeakPagedPoolUsage',
                        'QuotaPagedPoolUsage', 'QuotaPeakNonPagedPoolUsage',
                        'QuotaNonPagedPoolUsage', 'PagefileUsage', 'PeakPagefileUsage', 'PrivateUsage']]]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    psapi = ctypes.WinDLL('psapi', use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *[ctypes.POINTER(wintypes.FILETIME)] * 4]
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                 wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(MemoryCounters), wintypes.DWORD]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    # QUERY_INFORMATION | VM_READ | SYNCHRONIZE; the launched process belongs to this user.
    handle = kernel.OpenProcess(0x0410 | 0x00100000, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if kernel.WaitForSingleObject(handle, 0) != 0x00000102:  # WAIT_TIMEOUT means still running.
            raise OSError('Runtime process has exited')
        created, exited, system, user = (wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                      ctypes.byref(system), ctypes.byref(user)):
            raise ctypes.WinError(ctypes.get_last_error())
        memory = MemoryCounters()
        memory.cb = ctypes.sizeof(memory)
        if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(memory), memory.cb):
            raise ctypes.WinError(ctypes.get_last_error())
        name, size = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
        if not kernel.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())

        def ticks(value):
            return (value.dwHighDateTime << 32) | value.dwLowDateTime

        return {'pid': pid, 'executable': name.value, 'creationTime100ns': ticks(created),
                'cpuSeconds': (ticks(system) + ticks(user)) / 10_000_000,
                'memoryWorkingSetBytes': memory.WorkingSetSize, 'memoryPrivateBytes': memory.PrivateUsage}
    finally:
        kernel.CloseHandle(handle)


class WindowsProbe(HostProbe):
    """Attribute CPU/RAM to a fixed runtime PID, and GPU counters to the whole GPU."""
    def __init__(self, runtime_pid, vpn_peer=None):
        super().__init__(vpn_peer=vpn_peer)
        if not isinstance(runtime_pid, int) or isinstance(runtime_pid, bool) or runtime_pid <= 0:
            raise ValueError('A positive --runtime-pid is required for native Windows observations')
        self.pid = runtime_pid
        self.creation_time = None
        self.previous_cpu = None

    def reset_interval(self):
        """Do not span CPU averages across idle time between measurement sessions."""
        self.previous_cpu = None

    def tailscale_command(self):
        """Use the installed native CLI; a peer is optional for a local session."""
        executable = shutil.which('tailscale')
        return [executable] if self.peer and executable else None

    def process(self):
        """Use delta CPU seconds / monotonic seconds; 100% represents one core."""
        identity = {'backend': 'native-windows', 'pid': self.pid, 'scope': 'LÖVR process, including loaded CloudXR DLLs'}
        try:
            counters = read_process(self.pid)
            now = time.monotonic()
            if self.creation_time is None:
                self.creation_time = counters['creationTime100ns']
            if self.creation_time != counters['creationTime100ns']:
                raise OSError('Runtime PID was reused; refusing a different process')
            percentage, interval = None, None
            reason = 'First process sample; waiting for the next CPU counter'
            if self.previous_cpu is not None:
                previous_time, previous_cpu = self.previous_cpu
                interval = now - previous_time
                if interval > 0 and counters['cpuSeconds'] >= previous_cpu:
                    percentage = 100 * (counters['cpuSeconds'] - previous_cpu) / interval
                    reason = None
                else:
                    reason = 'Process CPU counter or monotonic clock reset; starting a new interval'
            self.previous_cpu = now, counters['cpuSeconds']
            return {**identity, 'available': True, 'executable': counters['executable'],
                    'metrics': {'cpuPercent': percentage, 'cpuIntervalSeconds': interval, 'cpuReason': reason,
                                'memoryWorkingSetBytes': counters['memoryWorkingSetBytes'],
                                'memoryPrivateBytes': counters['memoryPrivateBytes']}, 'counters': counters}
        except OSError as error:
            self.previous_cpu = None
            return {**identity, 'available': False, 'reason': str(error)[:1000]}

    def sample(self):
        """Retain the common sample layout without labelling a process as a container."""
        begin = time.monotonic()
        result = super().sample()
        result.update({'probeBackend': 'native-windows', 'process': self.process()})
        result['probeDurationMs'] = (time.monotonic() - begin) * 1000
        return result
