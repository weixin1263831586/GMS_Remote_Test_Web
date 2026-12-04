"""Bounded SSH leases keyed by target, authorization and credentials."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from collections import Counter, OrderedDict
from contextlib import suppress
from pathlib import Path
from weakref import WeakKeyDictionary

from foundation.ssh_security import known_hosts_path


_PROCESS_KEY = secrets.token_bytes(32)


def _file_version(path):
    try:
        resolved = Path(path).expanduser()
        stat = resolved.stat()
        return (str(resolved), stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
    except OSError:
        return (str(path), None)


def connection_pool_key(host, port, username, config):
    """A process-local, non-reversible credential fingerprint; no raw secrets."""
    if config.get("use_key_auth"):
        key_version = _file_version(config.get("private_key_path", "~/.ssh/id_rsa"))
        if key_version[-1] is None:
            # Agent/default key discovery is intentionally never pooled.
            return None
        credential = ("key", key_version)
    else:
        password = config.get("password") or config.get("ubuntu_pswd", "")
        if not password:
            return None
        credential = ("password", password)
    fingerprint = hmac.new(
        _PROCESS_KEY, repr(credential).encode("utf-8"), hashlib.sha256,
    ).hexdigest()
    return (
        host, int(port), username,
        str(config.get("authorization_scope") or "machine:controller"),
        str(config.get("credential_version") or ""),
        _file_version(known_hosts_path()),
        fingerprint,
    )


def close_ssh(client):
    if client is not None:
        pool = getattr(client, "_gms_lease_pool", None)
        if isinstance(pool, SSHConnectionPool):
            pool.forget(client)
        with suppress(Exception):
            client.close()


class SSHConnectionPool:
    """Bound concurrent checkouts and exclusive, credential-scoped idle leases."""

    def __init__(self, capacity=64, per_target=5, idle_seconds=120):
        if min(capacity, per_target, idle_seconds) <= 0:
            raise ValueError("SSH pool limits must be positive")
        self.capacity = capacity
        self.per_target = per_target
        self.idle_seconds = idle_seconds
        self._lock = threading.Lock()
        self._idle = OrderedDict()
        self._active = WeakKeyDictionary()
        self._connecting = Counter()
        self._closed = False

    def _expired_locked(self, now):
        clients = []
        for identity, (_, client, deadline) in list(self._idle.items()):
            if deadline <= now:
                self._idle.pop(identity)
                clients.append(client)
        return clients

    def prune(self):
        with self._lock:
            clients = self._expired_locked(time.monotonic())
        for client in clients:
            close_ssh(client)

    def checkout(self, key, create, healthy, *, target=None):
        target = target if target is not None else (key[:3] if key else None)
        with self._lock:
            if self._closed:
                return None
            active = Counter(self._active.values()) + self._connecting
            if sum(active.values()) >= self.capacity or active[target] >= self.per_target:
                return None
            self._connecting[target] += 1
        client = None
        try:
            self.prune()
            with self._lock:
                if self._closed:
                    return None
                match = next((i for i, entry in reversed(self._idle.items())
                              if key is not None and entry[0] == key), None)
                if match is not None:
                    _, client, _ = self._idle.pop(match)
            if client is not None:
                try:
                    usable = healthy(client)
                except Exception:
                    usable = False
                if not usable:
                    close_ssh(client)
                    client = None
            if client is None:
                client = create()
            with self._lock:
                if client is not None and not self._closed:
                    self._active[client] = target
                    client._gms_lease_pool = self
                    return client
            close_ssh(client)
            return None
        except BaseException:
            close_ssh(client)
            raise
        finally:
            with self._lock:
                self._connecting[target] -= 1
                if not self._connecting[target]:
                    del self._connecting[target]

    def forget(self, client):
        """Discard checkout accounting when a caller closes a failed lease."""
        with self._lock:
            self._active.pop(client, None)
            self._idle.pop(id(client), None)

    def release(self, client):
        if client is None:
            return
        key = getattr(client, "_gms_pool_key", None)
        now = time.monotonic()
        with self._lock:
            self._active.pop(client, None)
            expired = self._expired_locked(now)
            identity = id(client)
            if self._closed or not isinstance(key, tuple):
                expired.append(client)
            elif identity not in self._idle:
                same = [i for i, entry in self._idle.items() if entry[0] == key]
                while len(same) >= self.per_target:
                    _, old, _ = self._idle.pop(same.pop(0))
                    expired.append(old)
                while len(self._idle) >= self.capacity:
                    _, (_, old, _) = self._idle.popitem(last=False)
                    expired.append(old)
                self._idle[identity] = (key, client, now + self.idle_seconds)
        for old in expired:
            close_ssh(old)

    def close(self):
        with self._lock:
            self._closed = True
            clients = [entry[1] for entry in self._idle.values()]
            self._idle.clear()
        for client in clients:
            close_ssh(client)

    @property
    def closed(self):
        with self._lock:
            return self._closed

    @property
    def idle_count(self):
        with self._lock:
            return len(self._idle)
