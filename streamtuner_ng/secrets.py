"""OS credential storage, with an explicit owner-only file fallback."""
from __future__ import annotations

import os
import stat
import tempfile
import threading
import uuid
from pathlib import Path

from .security import valid_id

_FILE_PERSISTENT_ACLS = 0x00000008
_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_SE_FILE_OBJECT = 1
_DACL_SECURITY_INFORMATION = 0x00000004
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000


def _verify_posix_private_dir(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, probe = tempfile.mkstemp(
        prefix=f'tmp-protect-{os.getpid()}-{uuid.uuid4().hex[:8]}-',
        suffix='.tmp',
        dir=directory,
    )
    try:
        if hasattr(os, 'fchmod'):
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        mode = stat.S_IMODE(os.fstat(fd).st_mode)
        if mode & 0o077:
            raise OSError(
                'Refusing to store plaintext credentials on a filesystem that does not enforce owner-only permissions'
            )
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(probe)
        except OSError:
            pass


def _verify_windows_acl_volume(directory: Path) -> None:
    import ctypes

    directory.mkdir(parents=True, exist_ok=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.GetVolumePathNameW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
    kernel32.GetVolumePathNameW.restype = ctypes.c_int
    kernel32.GetVolumeInformationW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_wchar_p, ctypes.c_uint32,
    ]
    kernel32.GetVolumeInformationW.restype = ctypes.c_int

    target = str(directory)
    vol_buf = ctypes.create_unicode_buffer(max(260, len(target) + 16))
    if kernel32.GetVolumePathNameW(target, vol_buf, len(vol_buf)):
        root = vol_buf.value
    else:
        drive, _rest = os.path.splitdrive(target)
        root = (drive + '\\') if drive else target
    flags = ctypes.c_uint32(0)
    if not kernel32.GetVolumeInformationW(root, None, 0, None, None, ctypes.byref(flags), None, 0):
        raise OSError(f'Could not verify filesystem ACL support for {root}')
    if not (flags.value & _FILE_PERSISTENT_ACLS):
        raise OSError(
            'Refusing to store plaintext credentials on a filesystem that does not support ACL permissions'
        )


def restrict_windows_owner_only(path: Path) -> None:
    """Apply a protected owner+SYSTEM-only DACL to ``path`` on Windows NTFS."""
    if os.name != 'nt':
        return
    import ctypes

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)

    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    advapi32.OpenProcessToken.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.OpenProcessToken.restype = ctypes.c_int
    advapi32.GetTokenInformation.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
    ]
    advapi32.GetTokenInformation.restype = ctypes.c_int
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.ConvertSidToStringSidW.restype = ctypes.c_int
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = ctypes.c_int
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_int),
    ]
    advapi32.GetSecurityDescriptorDacl.restype = ctypes.c_int
    advapi32.SetNamedSecurityInfoW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    advapi32.SetNamedSecurityInfoW.restype = ctypes.c_uint32

    token = ctypes.c_void_p()
    sid_str_ptr = ctypes.c_void_p()
    sd_ptr = ctypes.c_void_p()
    try:
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
            raise OSError('Could not open current process token to restrict credential permissions')
        needed = ctypes.c_uint32(0)
        advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(needed))
        if not needed.value:
            raise OSError('Could not query current user SID to restrict credential permissions')
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(token, _TOKEN_USER, buf, needed.value, ctypes.byref(needed)):
            raise OSError('Could not read current user SID to restrict credential permissions')
        user_sid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p)).contents.value
        if not user_sid or not advapi32.ConvertSidToStringSidW(user_sid, ctypes.byref(sid_str_ptr)):
            raise OSError('Could not format current user SID to restrict credential permissions')
        sid_str = ctypes.wstring_at(sid_str_ptr.value)
        sddl = f'D:P(A;;FA;;;{sid_str})(A;;FA;;;SY)'
        if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(sd_ptr), None):
            raise OSError('Could not build owner-only security descriptor for credentials')
        present = ctypes.c_int(0)
        defaulted = ctypes.c_int(0)
        dacl = ctypes.c_void_p()
        if not advapi32.GetSecurityDescriptorDacl(sd_ptr, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)) or not present.value:
            raise OSError('Could not extract owner-only DACL for credentials')
        rc = advapi32.SetNamedSecurityInfoW(
            str(path),
            _SE_FILE_OBJECT,
            _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION,
            None, None, dacl, None,
        )
        if rc != 0:
            raise OSError(f'Could not apply owner-only ACL to credential file (error {rc})')
    finally:
        if sd_ptr.value:
            kernel32.LocalFree(sd_ptr)
        if sid_str_ptr.value:
            kernel32.LocalFree(sid_str_ptr)
        if token.value:
            kernel32.CloseHandle(token)


class SecretStore:
    def __init__(self, config):
        self.config = config
        self._lock = threading.RLock()
        self._state_lock = threading.Lock()
        record = config.load('secrets')
        record = record if isinstance(record, dict) else {}
        identity = record.get('id', '')
        self.identity = identity if isinstance(identity, str) and len(identity) == 32 and valid_id(identity) else uuid.uuid4().hex
        values = record.get('values', {})
        self.values = {k: v for k, v in values.items() if valid_id(k) and isinstance(v, str)} if isinstance(values, dict) else {}
        keys = record.get('keyring_keys', [])
        self.keyring_keys = {k for k in keys if valid_id(k)} if isinstance(keys, list) else set()
        self._cache = dict(self.values)
        self._backend_checked = False
        self._backend = None

    @property
    def service(self):
        return 'streamtuner-ng:' + self.identity

    def _secure_backend(self):
        with self._lock:
            return self._secure_backend_locked()

    def _secure_backend_locked(self):
        if self._backend_checked:
            return self._backend
        if os.environ.get('STREAMTUNER_KEYRING') == 'disabled':
            self._backend = None
            self._backend_checked = True
            return None
        try:
            import keyring
        except ImportError:
            self._backend = None
            self._backend_checked = True
            return None
        try:
            backend = keyring.get_keyring()
            candidates = getattr(backend, 'backends', [backend])
            secure = ('keyring.backends.SecretService', 'keyring.backends.Windows', 'keyring.backends.macOS')
            self._backend = next((b for b in candidates if type(b).__module__ in secure), None)
            self._backend_checked = True
        except Exception:
            self._backend = None
        return self._backend

    def _verify_private_storage(self) -> None:
        base_dir = getattr(self.config, 'dir', None)
        if base_dir is None:
            return
        directory = Path(base_dir)
        if os.name == 'nt':
            _verify_windows_acl_volume(directory)
        else:
            _verify_posix_private_dir(directory)

    def contains(self, key: str) -> bool:
        with self._state_lock:
            return key in self.values or key in self.keyring_keys

    def redaction_values(self, *, load_keyring: bool = False) -> tuple[str, ...]:
        if load_keyring:
            with self._lock:
                with self._state_lock:
                    keys = tuple(self.keyring_keys)
                for key in keys:
                    self._get_locked(key, '')
                with self._state_lock:
                    return tuple(v for v in self._cache.values() if isinstance(v, str) and v)
        with self._state_lock:
            return tuple(v for v in self._cache.values() if isinstance(v, str) and v)

    def get(self, key, default=''):
        with self._lock:
            return self._get_locked(key, default)

    def _get_locked(self, key, default=''):
        with self._state_lock:
            if key in self._cache:
                return self._cache[key]
            in_keyring = key in self.keyring_keys
        if in_keyring:
            backend = self._secure_backend_locked()
            if backend:
                try:
                    value = backend.get_password(self.service, key)
                    if isinstance(value, str):
                        with self._state_lock:
                            self._cache[key] = value
                        return value
                except Exception:
                    pass
        return default

    def set(self, key, value):
        with self._lock:
            self._set_locked(key, value)

    def _set_locked(self, key, value):
        if not valid_id(key) or not isinstance(value, str):
            raise ValueError('Invalid credential name or value')
        with self._state_lock:
            old_values = dict(self.values)
            old_keys = set(self.keyring_keys)
            old_cache = dict(self._cache)
        backend = self._secure_backend_locked()
        if value == '':
            if backend and key in old_keys:
                try:
                    backend.delete_password(self.service, key)
                except Exception:
                    pass
            with self._state_lock:
                self.values.pop(key, None)
                self.keyring_keys.discard(key)
                self._cache.pop(key, None)
                payload = {'id': self.identity, 'keyring_keys': sorted(self.keyring_keys), 'values': dict(self.values)}
            try:
                self.config.save('secrets', payload)
            except Exception:
                with self._state_lock:
                    self.values.clear()
                    self.values.update(old_values)
                    self.keyring_keys.clear()
                    self.keyring_keys.update(old_keys)
                    self._cache.clear()
                    self._cache.update(old_cache)
                raise
            return

        stored = False
        if backend:
            try:
                backend.set_password(self.service, key, value)
                stored = True
            except Exception:
                stored = False
        if not stored:
            self._verify_private_storage()
        with self._state_lock:
            if stored:
                self.keyring_keys.add(key)
                self.values.pop(key, None)
            else:
                self.values[key] = value
                self.keyring_keys.discard(key)
            self._cache[key] = value
            payload = {'id': self.identity, 'keyring_keys': sorted(self.keyring_keys), 'values': dict(self.values)}
        try:
            # Atomic writes are created mode 0600 (and owner-only ACL on Windows). Never store credentials in settings.
            self.config.save('secrets', payload)
        except Exception:
            with self._state_lock:
                self.values.clear()
                self.values.update(old_values)
                self.keyring_keys.clear()
                self.keyring_keys.update(old_keys)
                self._cache.clear()
                self._cache.update(old_cache)
            raise

    @property
    def status(self):
        with self._state_lock:
            has_values = bool(self.values)
            has_keyring = bool(self.keyring_keys)
        if has_values:
            return 'Secrets are stored in an owner-only local file because the system credential store is unavailable.'
        if has_keyring:
            return 'Secrets are stored in the system credential store.'
        return 'Secrets use the system credential store when available; otherwise an owner-only local file.'
