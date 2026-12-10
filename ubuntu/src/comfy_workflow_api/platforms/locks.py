"""Advisory descriptor locks, including shared locks. Closing the handle releases them."""
import os

if os.name != "nt":
    from fcntl import LOCK_EX, LOCK_NB, LOCK_SH, LOCK_UN, flock
else:
    import ctypes
    from ctypes import wintypes
    import msvcrt

    LOCK_SH, LOCK_EX, LOCK_NB, LOCK_UN = 1, 2, 4, 8

    class _Overlapped(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                    ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD), ("hEvent", wintypes.HANDLE)]

    _dll = ctypes.WinDLL("kernel32", use_last_error=True)
    _lock = _dll.LockFileEx
    _unlock = _dll.UnlockFileEx
    _args = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
             ctypes.POINTER(_Overlapped)]
    _lock.argtypes, _unlock.argtypes = [_args[0], wintypes.DWORD, *_args[1:]], _args
    _lock.restype = _unlock.restype = wintypes.BOOL

    def flock(stream, op):
        handle = msvcrt.get_osfhandle(stream if isinstance(stream, int) else stream.fileno())
        offset = _Overlapped()
        if op == LOCK_UN:
            ok = _unlock(handle, 0, 1, 0, ctypes.byref(offset))
        else:
            flags = (2 if op & LOCK_EX else 0) | (1 if op & LOCK_NB else 0)
            ok = _lock(handle, flags, 0, 1, 0, ctypes.byref(offset))
        if not ok:
            err = ctypes.get_last_error()
            if err == 33 and op & LOCK_NB:
                raise BlockingIOError(err, "File lock is already held")
            raise ctypes.WinError(err)
