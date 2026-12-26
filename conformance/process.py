"""Start an adapter so that it can be stopped together with everything it starts.

On Windows, the python.exe of a virtual environment only starts the real one. Killing just that
process would close the real one's stdin, and it would shut down cleanly instead of crashing.
"""
import os
import signal
import subprocess

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _kernel = ctypes.WinDLL("kernel32")
    _kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    _resume = ctypes.WinDLL("ntdll").NtResumeProcess
    _resume.argtypes = [wintypes.HANDLE]
    CREATE_SUSPENDED = 4


class Tree:
    """One process and its descendants. Only these are ever stopped."""

    def __init__(self, command, **options):
        self.job = None
        if os.name != "nt":
            self.process = subprocess.Popen(command, start_new_session=True, **options)
            return
        # It waits until it is in the job, so nothing it starts can be outside.
        self.process = subprocess.Popen(command, creationflags=CREATE_SUSPENDED, **options)
        self.job = _kernel.CreateJobObjectW(None, None)
        if self.job:
            _kernel.AssignProcessToJobObject(self.job, int(self.process._handle))
        _resume(int(self.process._handle))

    def kill(self):
        if self.job:
            _kernel.TerminateJobObject(self.job, 1)
        elif os.name != "nt":
            self._kill_group()
        self.process.kill()

    def _kill_group(self):
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass  # Nobody is left in it.

    def release(self):
        """Stop whatever the process left running when it ended."""
        if self.job:
            _kernel.TerminateJobObject(self.job, 1)
            _kernel.CloseHandle(self.job)
            self.job = None
        elif os.name != "nt":
            self._kill_group()
