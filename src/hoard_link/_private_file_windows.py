"""Create a writable Windows file with a protected DACL from its first open."""

import ctypes
from ctypes import wintypes
import msvcrt
import os


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [("length", wintypes.DWORD), ("descriptor", wintypes.LPVOID),
                ("inherit_handle", wintypes.BOOL)]


_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_security = ctypes.WinDLL("advapi32", use_last_error=True)

_kernel.GetCurrentProcess.restype = wintypes.HANDLE
_kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
_kernel.CloseHandle.restype = wintypes.BOOL
_kernel.LocalFree.argtypes = (wintypes.LPVOID,)
_kernel.LocalFree.restype = wintypes.LPVOID
_kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                ctypes.POINTER(_SecurityAttributes), wintypes.DWORD,
                                wintypes.DWORD, wintypes.HANDLE)
_kernel.CreateFileW.restype = wintypes.HANDLE
_kernel.GetVolumeInformationByHandleW.argtypes = (
    wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.LPDWORD, wintypes.LPDWORD,
    wintypes.LPDWORD, wintypes.LPWSTR, wintypes.DWORD,
)
_kernel.GetVolumeInformationByHandleW.restype = wintypes.BOOL
_security.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
_security.OpenProcessToken.restype = wintypes.BOOL
_security.GetTokenInformation.argtypes = (
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.LPDWORD,
)
_security.GetTokenInformation.restype = wintypes.BOOL
_security.ConvertSidToStringSidW.argtypes = (wintypes.LPVOID, ctypes.POINTER(wintypes.LPVOID))
_security.ConvertSidToStringSidW.restype = wintypes.BOOL
_security.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
    wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID), wintypes.LPDWORD,
)
_security.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL


def _process_user_sid() -> str:
    token = wintypes.HANDLE()
    if not _security.OpenProcessToken(_kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        token_user, size = 1, wintypes.DWORD()
        _security.GetTokenInformation(token, token_user, None, 0, ctypes.byref(size))
        if not size.value:
            raise ctypes.WinError(ctypes.get_last_error())
        buffer = ctypes.create_string_buffer(size.value)
        if not _security.GetTokenInformation(token, token_user, buffer, len(buffer), ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        sid = ctypes.cast(buffer, ctypes.POINTER(wintypes.LPVOID)).contents   # TOKEN_USER starts with a PSID.
        text = wintypes.LPVOID()
        if not _security.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return ctypes.wstring_at(text)
        finally:
            _kernel.LocalFree(text)
    finally:
        _kernel.CloseHandle(token)


def open_private_file(path: str) -> int:
    """Return a new CRT fd restricted to the process account, SYSTEM and Administrators."""
    user = _process_user_sid()
    descriptor = wintypes.LPVOID()
    dacl = f"D:P(A;;FA;;;{user})(A;;FA;;;SY)(A;;FA;;;BA)"
    if not _security.ConvertStringSecurityDescriptorToSecurityDescriptorW(dacl, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        attrs = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, False)
        generic_write, create_new, normal_file = 0x40000000, 1, 0x80
        handle = _kernel.CreateFileW(path, generic_write, 0, ctypes.byref(attrs), create_new, normal_file, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        _kernel.LocalFree(descriptor)
    try:
        flags = wintypes.DWORD()
        if not _kernel.GetVolumeInformationByHandleW(handle, None, 0, None, None, ctypes.byref(flags), None, 0):
            raise ctypes.WinError(ctypes.get_last_error())
        if not flags.value & 0x0008:  # FILE_PERSISTENT_ACLS
            raise PermissionError("This volume cannot protect private files with an ACL")
        return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
    except BaseException:
        _kernel.CloseHandle(handle)
        raise
