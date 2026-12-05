"""Owned process trees; Windows children stay suspended until assigned to a job."""

import os
import signal
import subprocess
import sys


class ProcessTree:
    def __init__(self):
        self.job = None
        self.process = None
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class Limits(ctypes.Structure):
                _fields_ = [("times", ctypes.c_int64 * 2), ("flags", wintypes.DWORD), ("minimum", ctypes.c_size_t), ("maximum", ctypes.c_size_t), ("active", wintypes.DWORD), ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD)]

            class ExtendedLimits(ctypes.Structure):
                _fields_ = [("basic", Limits), ("io", ctypes.c_uint64 * 6), ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t), ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t)]

            self.api = ctypes.WinDLL("kernel32", use_last_error=True)
            for name, arguments, result in (
                ("CreateJobObjectW", [ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
                ("SetInformationJobObject", [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL),
                ("AssignProcessToJobObject", [wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
                ("TerminateJobObject", [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
                ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
                ("QueryInformationJobObject", [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p], wintypes.BOOL),
            ):
                function = getattr(self.api, name)
                function.argtypes, function.restype = arguments, result
            self.job = self.api.CreateJobObjectW(None, None)
            if not self.job:
                raise ctypes.WinError(ctypes.get_last_error())
            limits = ExtendedLimits()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not self.api.SetInformationJobObject(self.job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                self.api.CloseHandle(self.job)
                self.job = None
                raise ctypes.WinError(ctypes.get_last_error())

    def start(self, command, **options):
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            options["creationflags"] = 0x4 | 0x08000000  # suspended, hidden
            self.process = subprocess.Popen(command, **options)
            try:
                if not self.api.AssignProcessToJobObject(self.job, int(getattr(self.process, "_handle"))):
                    raise ctypes.WinError(ctypes.get_last_error())
                # Popen closes the primary thread handle. Resume the suspended process
                # only after its descendants are guaranteed to inherit the job.
                resume = ctypes.WinDLL("ntdll").NtResumeProcess
                resume.argtypes, resume.restype = [wintypes.HANDLE], ctypes.c_long
                if resume(int(getattr(self.process, "_handle"))) < 0:
                    raise OSError("Cannot resume managed process")
            except BaseException:
                self.process.kill()
                self.process.wait()
                for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                    if stream is not None:
                        stream.close()
                raise
        else:
            self.process = subprocess.Popen(command, start_new_session=True, **options)
        return self.process

    def close(self):
        if sys.platform == "win32":
            import ctypes
            import time
            confirmed = True
            if self.job:
                confirmed = bool(self.api.TerminateJobObject(self.job, 1))
                # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION.ActiveProcesses
                accounting = ctypes.create_string_buffer(48)
                expires = time.monotonic() + 2
                while confirmed:
                    confirmed = bool(self.api.QueryInformationJobObject(self.job, 1, accounting, 48, None))
                    if not confirmed or int.from_bytes(accounting.raw[40:44], "little") == 0:
                        break
                    if time.monotonic() >= expires:
                        confirmed = False
                        break
                    time.sleep(0.01)
                confirmed = bool(self.api.CloseHandle(self.job)) and confirmed
                self.job = None
            return confirmed
        if self.process is not None:
            if sys.platform == "darwin":
                try:
                    getattr(os, "killpg")(self.process.pid, getattr(signal, "SIGSTOP"))
                except OSError:
                    pass
            try:
                getattr(os, "killpg")(self.process.pid, getattr(signal, "SIGKILL"))
            except ProcessLookupError:
                pass
            except OSError:
                return False
        return True
