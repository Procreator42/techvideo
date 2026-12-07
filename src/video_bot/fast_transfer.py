"""Performance helpers: OpenSSL AES-IGE acceleration and parallel chunked upload."""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import logging
import os
import sys
from pathlib import Path
from typing import Awaitable, Callable

from telethon import TelegramClient, helpers, utils
from telethon.errors import FloodWaitError
from telethon.tl import functions, types

logger = logging.getLogger(__name__)

AES_ENCRYPT = 1
AES_DECRYPT = 0
AES_MAXNR = 14
BIG_FILE_THRESHOLD = 10 * 1024 * 1024  # 10 MiB


class _AESKey(ctypes.Structure):
    _fields_ = [
        ("rd_key", ctypes.c_uint32 * (4 * (AES_MAXNR + 1))),
        ("rounds", ctypes.c_uint),
    ]


def _load_openssl_libcrypto() -> ctypes.CDLL | None:
    """Locate an OpenSSL libcrypto shared library on Windows, Linux, or macOS."""
    candidates: list[str] = []
    if sys.platform == "win32":
        dll_dir = Path(sys.base_prefix) / "DLLs"
        candidates.extend(
            str(dll_dir / name)
            for name in ("libcrypto-3.dll", "libcrypto-3-x64.dll", "libcrypto-1_1.dll")
            if (dll_dir / name).is_file()
        )
    else:
        found = ctypes.util.find_library("crypto")
        if found:
            candidates.append(found)
        candidates.extend(("libcrypto.so.3", "libcrypto.so.1.1", "libcrypto.dylib"))

    for name in candidates:
        try:
            dll = ctypes.CDLL(name)
            if (
                hasattr(dll, "AES_set_encrypt_key")
                and hasattr(dll, "AES_set_decrypt_key")
                and hasattr(dll, "AES_ige_encrypt")
            ):
                return dll
        except OSError:
            continue
    return None


def enable_fast_aes() -> bool:
    """Enable C-accelerated OpenSSL AES-IGE in Telethon when cryptg/libssl is missing."""
    from telethon.crypto import aes as telethon_aes
    from telethon.crypto import libssl as telethon_libssl

    if telethon_aes.cryptg is not None or (
        telethon_libssl.encrypt_ige is not None and telethon_libssl.decrypt_ige is not None
    ):
        return True

    dll = _load_openssl_libcrypto()
    if dll is None:
        logger.warning("OpenSSL libcrypto DLL not found; Telethon will use slower pyaes.")
        return False

    dll.AES_set_encrypt_key.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(_AESKey)]
    dll.AES_set_encrypt_key.restype = ctypes.c_int
    dll.AES_set_decrypt_key.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(_AESKey)]
    dll.AES_set_decrypt_key.restype = ctypes.c_int
    dll.AES_ige_encrypt.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(_AESKey),
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    dll.AES_ige_encrypt.restype = None

    def _run_ige(data: bytes, key: bytes, iv: bytes, mode: int) -> bytes:
        n = len(data)
        if n == 0:
            return b""
        aes_key = _AESKey()
        key_buf = (ctypes.c_ubyte * len(key)).from_buffer_copy(key)
        iv_buf = (ctypes.c_ubyte * len(iv)).from_buffer_copy(iv)
        in_buf = (ctypes.c_ubyte * n).from_buffer_copy(data)
        out_buf = (ctypes.c_ubyte * n)()

        key_bits = len(key) * 8
        if mode == AES_ENCRYPT:
            dll.AES_set_encrypt_key(key_buf, key_bits, ctypes.byref(aes_key))
        else:
            dll.AES_set_decrypt_key(key_buf, key_bits, ctypes.byref(aes_key))

        dll.AES_ige_encrypt(in_buf, out_buf, n, ctypes.byref(aes_key), iv_buf, mode)
        return ctypes.string_at(out_buf, n)

    def _encrypt_ige(plain_text: bytes, key: bytes, iv: bytes) -> bytes:
        return _run_ige(plain_text, key, iv, AES_ENCRYPT)

    def _decrypt_ige(cipher_text: bytes, key: bytes, iv: bytes) -> bytes:
        return _run_ige(cipher_text, key, iv, AES_DECRYPT)

    telethon_libssl.encrypt_ige = _encrypt_ige
    telethon_libssl.decrypt_ige = _decrypt_ige
    logger.info("Enabled C-accelerated OpenSSL AES-IGE via %s", dll._name)
    return True


async def fast_upload_file(
    client: TelegramClient,
    file_path: Path,
    progress_callback: Callable[[int, int], Awaitable[None] | None] | None = None,
    concurrency: int = 8,
) -> types.InputFile | types.InputFileBig:
    """Upload a file using pipelined concurrent chunks for files over 10 MiB."""
    file_size = os.path.getsize(file_path)
    if file_size <= BIG_FILE_THRESHOLD:
        return await client.upload_file(
            str(file_path),
            file_size=file_size,
            progress_callback=progress_callback,
        )

    part_size_kb = utils.get_appropriated_part_size(file_size)
    part_size = int(part_size_kb * 1024)
    part_count = (file_size + part_size - 1) // part_size
    file_id = helpers.generate_random_long()
    file_name = file_path.name

    next_part = 0
    uploaded_bytes = 0
    worker_count = min(concurrency, part_count)

    with open(file_path, "rb") as fp:

        async def _worker() -> None:
            nonlocal next_part, uploaded_bytes
            while True:
                part_index = next_part
                if part_index >= part_count:
                    return
                next_part += 1

                fp.seek(part_index * part_size)
                chunk = fp.read(part_size)

                request = functions.upload.SaveBigFilePartRequest(
                    file_id=file_id,
                    file_part=part_index,
                    file_total_parts=part_count,
                    bytes=chunk,
                )

                for attempt in range(4):
                    try:
                        ok = await client(request)
                        if not ok:
                            raise RuntimeError(f"Telegram rejected file part {part_index}.")
                        break
                    except FloodWaitError as exc:
                        if attempt == 3:
                            raise
                        await asyncio.sleep(exc.seconds + 1)

                uploaded_bytes += len(chunk)
                if progress_callback is not None:
                    res = progress_callback(uploaded_bytes, file_size)
                    if asyncio.iscoroutine(res):
                        await res

        async with asyncio.TaskGroup() as tg:
            for _ in range(worker_count):
                tg.create_task(_worker())

    return types.InputFileBig(
        id=file_id,
        parts=part_count,
        name=file_name,
    )
