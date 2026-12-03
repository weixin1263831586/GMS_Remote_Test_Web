"""Bounded idle SSH leases keyed by target, authorization and credentials."""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
from collections import OrderedDict
from contextlib import suppress
from pathlib import Path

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
        with suppress(Exception):
            client.close()


class SSHConnectionPool:
    """Only idle clients live in this pool; every checkout is exclusive."""

    def __init__(self, capacity=64, per_target=5, idle_seconds=120):
        if min(capacity, per_target, idle_seconds) <= 0:
            raise ValueError("SSH pool limits must be positive")
        self.capacity = capacity
        self.per_target = per_target
        self.idle_seconds = idle_seconds
        self._lock = threading.Lock()
        self._idle = OrderedDict()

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

    def checkout(self, key, create, healthy):
        while key is not None:
            self.prune()
            with self._lock:
                match = next((i for i, entry in reversed(self._idle.items())
                              if entry[0] == key), None)
                if match is None:
                    break
                _, client, _ = self._idle.pop(match)
            try:
                if healthy(client):
                    return client
            except Exception:
                pass
            close_ssh(client)
        return create()

    def release(self, client):
        key = getattr(client, "_gms_pool_key", None)
        if not isinstance(key, tuple):
            close_ssh(client)
            return
        now = time.monotonic()
        with self._lock:
            expired = self._expired_locked(now)
            identity = id(client)
            if identity not in self._idle:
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
            clients = [entry[1] for entry in self._idle.values()]
            self._idle.clear()
        for client in clients:
            close_ssh(client)

    @property
    def idle_count(self):
        with self._lock:
            return len(self._idle)
