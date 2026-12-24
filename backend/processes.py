"""Windows process lifecycle for a single owned quantizer and its descendants."""

import ctypes
import math
import os
import subprocess
from ctypes import wintypes
from pathlib import Path
from threading import Lock
from typing import TextIO

_SIZE_T = ctypes.c_size_t
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_DWORD_ERROR = 0xFFFFFFFF
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 258
_ERROR_NO_MORE_FILES = 18
_ERROR_INVALID_PARAMETER = 87
_ERROR_INSUFFICIENT_BUFFER = 122
_THREAD_ACCESS = 0x0800 | 0x0002 | 0x00100000  # Query owner, suspend/resume, and synchronize.
_TH32CS_SNAPTHREAD = 0x00000004
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
_PROC_THREAD_ATTRIBUTE_JOB_LIST = 0x0002000D
_STARTF_USESTDHANDLES = 0x00000100
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_CREATE_NO_WINDOW = 0x08000000


class _BasicJobLimits(ctypes.Structure):
    _fields_ = [
        ("per_process_user_time", ctypes.c_int64),
        ("per_job_user_time", ctypes.c_int64),
        ("flags", wintypes.DWORD),
        ("minimum_working_set", _SIZE_T),
        ("maximum_working_set", _SIZE_T),
        ("active_process_limit", wintypes.DWORD),
        ("affinity", _SIZE_T),
        ("priority_class", wintypes.DWORD),
        ("scheduling_class", wintypes.DWORD),
    ]


class _JobLimits(ctypes.Structure):
    _fields_ = [
        ("basic", _BasicJobLimits),
        ("io_counters", ctypes.c_uint64 * 6),
        ("process_memory_limit", _SIZE_T),
        ("job_memory_limit", _SIZE_T),
        ("peak_process_memory_used", _SIZE_T),
        ("peak_job_memory_used", _SIZE_T),
    ]


class _StartupInfo(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD),
        ("reserved", wintypes.LPWSTR),
        ("desktop", wintypes.LPWSTR),
        ("title", wintypes.LPWSTR),
        ("x", wintypes.DWORD),
        ("y", wintypes.DWORD),
        ("x_size", wintypes.DWORD),
        ("y_size", wintypes.DWORD),
        ("x_count_chars", wintypes.DWORD),
        ("y_count_chars", wintypes.DWORD),
        ("fill_attribute", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("show_window", wintypes.WORD),
        ("reserved_size", wintypes.WORD),
        ("reserved_bytes", ctypes.c_void_p),
        ("stdin", wintypes.HANDLE),
        ("stdout", wintypes.HANDLE),
        ("stderr", wintypes.HANDLE),
    ]


class _StartupInfoEx(ctypes.Structure):
    _fields_ = [("info", _StartupInfo), ("attributes", ctypes.c_void_p)]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [
        ("process", wintypes.HANDLE),
        ("thread", wintypes.HANDLE),
        ("pid", wintypes.DWORD),
        ("thread_id", wintypes.DWORD),
    ]


class _ThreadEntry(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD),
        ("usage", wintypes.DWORD),
        ("thread_id", wintypes.DWORD),
        ("owner_pid", wintypes.DWORD),
        ("base_priority", wintypes.LONG),
        ("priority_delta", wintypes.LONG),
        ("flags", wintypes.DWORD),
    ]


if os.name == "nt":
    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)

    def _win_function(name, result_type, *argument_types):
        function = getattr(_kernel, name)
        function.restype = result_type
        function.argtypes = argument_types
        return function

    _create_job = _win_function("CreateJobObjectW", wintypes.HANDLE, ctypes.c_void_p, wintypes.LPCWSTR)
    _set_job_information = _win_function(
        "SetInformationJobObject", wintypes.BOOL, wintypes.HANDLE, wintypes.INT, ctypes.c_void_p, wintypes.DWORD,
    )
    _terminate_job = _win_function("TerminateJobObject", wintypes.BOOL, wintypes.HANDLE, wintypes.UINT)
    _initialize_attributes = _win_function(
        "InitializeProcThreadAttributeList",
        wintypes.BOOL, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_SIZE_T),
    )
    _update_attribute = _win_function(
        "UpdateProcThreadAttribute",
        wintypes.BOOL, ctypes.c_void_p, wintypes.DWORD, _SIZE_T, ctypes.c_void_p, _SIZE_T,
        ctypes.c_void_p, ctypes.c_void_p,
    )
    _delete_attributes = _win_function("DeleteProcThreadAttributeList", None, ctypes.c_void_p)
    _create_process = _win_function(
        "CreateProcessW",
        wintypes.BOOL, wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL,
        wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(_StartupInfo),
        ctypes.POINTER(_ProcessInformation),
    )
    _close_handle = _win_function("CloseHandle", wintypes.BOOL, wintypes.HANDLE)
    _wait_handle = _win_function("WaitForSingleObject", wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD)
    _get_exit_code = _win_function(
        "GetExitCodeProcess", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
    )
    _create_snapshot = _win_function("CreateToolhelp32Snapshot", wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD)
    _thread_first = _win_function("Thread32First", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(_ThreadEntry))
    _thread_next = _win_function("Thread32Next", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(_ThreadEntry))
    _open_thread = _win_function("OpenThread", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _thread_owner = _win_function("GetProcessIdOfThread", wintypes.DWORD, wintypes.HANDLE)
    _suspend_thread = _win_function("SuspendThread", wintypes.DWORD, wintypes.HANDLE)
    _resume_thread = _win_function("ResumeThread", wintypes.DWORD, wintypes.HANDLE)


def _require_success(result: int) -> None:
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())


def _create_owned_job() -> int:
    job = _create_job(None, None)
    _require_success(job)
    limits = _JobLimits()
    limits.basic.flags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    try:
        _require_success(
            _set_job_information(job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits))
        )
    except BaseException:
        _close_handle(job)
        raise
    return job


def _start_child(args: list[str], cwd: Path, job: int, stdin: int, stdout: int) -> _ProcessInformation:
    size = _SIZE_T()
    _initialize_attributes(None, 2, 0, ctypes.byref(size))
    if ctypes.get_last_error() != _ERROR_INSUFFICIENT_BUFFER or not size.value:
        raise ctypes.WinError(ctypes.get_last_error())

    attributes = ctypes.create_string_buffer(size.value)
    inheritable_handles = (wintypes.HANDLE * 2)(stdin, stdout)
    jobs = (wintypes.HANDLE * 1)(job)
    info = _StartupInfoEx()
    info.info.size = ctypes.sizeof(info)
    info.info.flags = _STARTF_USESTDHANDLES
    info.info.stdin = stdin
    info.info.stdout = stdout
    info.info.stderr = stdout
    info.attributes = ctypes.addressof(attributes)
    process = _ProcessInformation()
    command = ctypes.create_unicode_buffer(subprocess.list2cmdline(args))

    _require_success(_initialize_attributes(attributes, 2, 0, ctypes.byref(size)))
    try:
        _require_success(_update_attribute(
            attributes, 0, _PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
            inheritable_handles, ctypes.sizeof(inheritable_handles), None, None,
        ))
        # Job membership is assigned during creation, before any child code can run.
        _require_success(_update_attribute(
            attributes, 0, _PROC_THREAD_ATTRIBUTE_JOB_LIST, jobs, ctypes.sizeof(jobs), None, None,
        ))
        _require_success(_create_process(
            args[0], command, None, None, True, _CREATE_NO_WINDOW | _EXTENDED_STARTUPINFO_PRESENT, None,
            os.fspath(cwd), ctypes.byref(info.info), ctypes.byref(process),
        ))
    finally:
        _delete_attributes(attributes)
    _close_handle(process.thread)
    return process


def _spawn(args: list[str], cwd: Path, job: int) -> tuple[_ProcessInformation, TextIO]:
    import msvcrt

    read_fd, write_fd = os.pipe()
    try:
        stdout = os.fdopen(read_fd, "r", encoding="utf-8", errors="replace")
        try:
            with open(os.devnull, "rb") as stdin:
                os.set_inheritable(stdin.fileno(), True)
                os.set_inheritable(write_fd, True)
                process = _start_child(
                    args, cwd, job, msvcrt.get_osfhandle(stdin.fileno()), msvcrt.get_osfhandle(write_fd),
                )
            return process, stdout
        except BaseException:
            stdout.close()
            raise
    finally:
        os.close(write_fd)


def _thread_ids(pid: int) -> set[int]:
    snapshot = _create_snapshot(_TH32CS_SNAPTHREAD, 0)
    if snapshot == _INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())

    entry = _ThreadEntry(size=ctypes.sizeof(_ThreadEntry))
    ids = set()
    try:
        found = _thread_first(snapshot, ctypes.byref(entry))
        while found:
            if entry.owner_pid == pid:
                ids.add(entry.thread_id)
            found = _thread_next(snapshot, ctypes.byref(entry))
        error = ctypes.get_last_error()
        if error != _ERROR_NO_MORE_FILES:
            raise ctypes.WinError(error)
        return ids
    finally:
        _close_handle(snapshot)


class ManagedProcess:
    """Run and pause an owned Windows child. Read stdout before calling close."""

    def __init__(self, args: list[str], cwd: Path) -> None:
        if os.name != "nt":
            raise OSError("LlamaQuant process control requires Windows.")
        if not args or not Path(args[0]).is_absolute():
            raise ValueError("An absolute executable path is required.")
        self._lock = Lock()
        self._args = args
        self._suspended: dict[int, int] = {}
        self._exit_code: int | None = None
        self._closed = False
        self._job = _create_owned_job()
        try:
            self._process, self.stdout = _spawn(args, cwd, self._job)
        except BaseException:
            _close_handle(self._job)
            raise
        self.pid = self._process.pid

    def _wait(self, milliseconds: int) -> int | None:
        if self._exit_code is not None:
            return self._exit_code
        result = _wait_handle(self._process.process, milliseconds)
        if result == _WAIT_TIMEOUT:
            return None
        if result != _WAIT_OBJECT_0:
            raise ctypes.WinError(ctypes.get_last_error())
        code = wintypes.DWORD()
        _require_success(_get_exit_code(self._process.process, ctypes.byref(code)))
        self._exit_code = code.value
        return self._exit_code

    def poll(self) -> int | None:
        return self._wait(0)

    def wait(self, timeout: float | None = None) -> int:
        milliseconds = (
            _DWORD_ERROR if timeout is None else min(max(0, math.ceil(timeout * 1000)), _DWORD_ERROR - 1)
        )
        code = self._wait(milliseconds)
        if code is None:
            raise subprocess.TimeoutExpired(self._args, timeout)
        return code

    def pause(self) -> None:
        with self._lock:
            if self.poll() is not None:
                raise ProcessLookupError("The quantization process has exited.")
            if self._suspended:
                return
            try:
                # Threads can be created during enumeration. Repeat until the owned process is quiescent.
                for _ in range(16):
                    pending = _thread_ids(self.pid) - self._suspended.keys()
                    if not pending and self._suspended and self.poll() is None:
                        return
                    for thread_id in pending:
                        self._suspend(thread_id)
                    if self.poll() is not None:
                        raise ProcessLookupError("The quantization process has exited.")
                raise OSError("The quantization threads did not reach a stable paused state.")
            except BaseException:
                self._resume()
                raise

    def _suspend(self, thread_id: int) -> None:
        handle = _open_thread(_THREAD_ACCESS, False, thread_id)
        if not handle:
            error = ctypes.get_last_error()
            if error == _ERROR_INVALID_PARAMETER:
                return  # The thread exited after the snapshot.
            raise ctypes.WinError(error)
        try:
            # An identifier can be recycled after the snapshot. Keep only handles to this child.
            owner = _thread_owner(handle)
            if not owner and _wait_handle(handle, 0) != _WAIT_OBJECT_0:
                raise ctypes.WinError(ctypes.get_last_error())
            if owner != self.pid:
                return
            prior = _suspend_thread(handle)
            if prior == _DWORD_ERROR:
                error = ctypes.get_last_error()
                if _wait_handle(handle, 0) == _WAIT_OBJECT_0:
                    return
                raise ctypes.WinError(error)
            self._suspended[thread_id] = handle
            handle = None
        finally:
            if handle is not None:
                _close_handle(handle)

    def _resume(self) -> None:
        failure = None
        for handle in self._suspended.values():
            if _resume_thread(handle) == _DWORD_ERROR:
                error = ctypes.get_last_error()
                if _wait_handle(handle, 0) != _WAIT_OBJECT_0:
                    failure = ctypes.WinError(error)
            _close_handle(handle)
        self._suspended.clear()
        if failure is not None:
            # A partially resumed quantization cannot be exposed as running or paused.
            _require_success(_terminate_job(self._job, 1))
            raise failure

    def resume(self) -> None:
        with self._lock:
            if self.poll() is not None:
                raise ProcessLookupError("The quantization process has exited.")
            self._resume()

    def terminate(self) -> None:
        with self._lock:
            if not self._closed:
                _require_success(_terminate_job(self._job, 1))

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            # Closing the last job handle also stops a paused child or any surviving descendants.
            _require_success(_close_handle(self._job))
            try:
                self.wait()
            finally:
                for handle in self._suspended.values():
                    _close_handle(handle)
                self._suspended.clear()
                self.stdout.close()
                _close_handle(self._process.process)
                self._closed = True
