# -*- coding: utf-8 -*-
"""
本地密钥保护

Windows 上用系统 DPAPI（CryptProtectData）加密，密文只能由「同一 Windows 用户」
在「同一台机器」上解密，不需要额外依赖。其他平台或加密不可用时退回明文，
行为与旧版本一致。

存储格式：``dpapi:<base64>``；没有该前缀的值视为旧版明文（加载后会自动迁移）。
"""
import base64
import logging
import sys

logger = logging.getLogger("autoslide")

PREFIX = "dpapi:"
_ENTROPY_NOTE = "AutoSlide"


def is_available() -> bool:
    """当前平台是否支持加密存储。"""
    return sys.platform == "win32"


def is_protected(value) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def protect(plain: str) -> str:
    """加密明文；空串、已加密值或平台不支持时原样返回。"""
    if not plain or is_protected(plain) or not is_available():
        return plain
    try:
        cipher = _crypt(plain.encode("utf-8"), protect=True)
        return PREFIX + base64.b64encode(cipher).decode("ascii")
    except Exception as e:
        logger.warning("密钥加密失败，将以明文保存: %s", e)
        return plain


def unprotect(value: str) -> str:
    """解密；非加密值（旧版明文）原样返回；解密失败返回空串（需用户重新填写）。"""
    if not is_protected(value):
        return value
    try:
        cipher = base64.b64decode(value[len(PREFIX):])
        return _crypt(cipher, protect=False).decode("utf-8")
    except Exception as e:
        logger.warning("密钥解密失败（可能来自其他用户/机器），请重新填写: %s", e)
        return ""


def _crypt(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    blob_ptr = ctypes.POINTER(DataBlob)
    crypt32.CryptProtectData.argtypes = [
        blob_ptr, wintypes.LPCWSTR, blob_ptr, ctypes.c_void_p, ctypes.c_void_p,
        wintypes.DWORD, blob_ptr,
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    crypt32.CryptUnprotectData.argtypes = [
        blob_ptr, ctypes.POINTER(wintypes.LPWSTR), blob_ptr, ctypes.c_void_p,
        ctypes.c_void_p, wintypes.DWORD, blob_ptr,
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    buf = ctypes.create_string_buffer(data, len(data))
    in_blob = DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = DataBlob()
    if protect:
        ok = crypt32.CryptProtectData(
            ctypes.byref(in_blob), _ENTROPY_NOTE, None, None, None, 0, ctypes.byref(out_blob)
        )
    else:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
        )
    if not ok:
        raise OSError(ctypes.WinError())
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))
