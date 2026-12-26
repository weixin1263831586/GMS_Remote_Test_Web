"""Bounded SSH leases keyed by target, authorization and credentials."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from collections import Counter, OrderedDict
from contextlib import nullcontext, suppress
from pathlib import Path
from weakref import WeakKeyDictionary

from paramiko import Channel, SFTPClient, SFTPFile, Transport
from paramiko.channel import ChannelFile

from foundation.ssh_runtime.security import known_hosts_path


_PROCESS_KEY = secrets.token_bytes(32)
_DERIVED_CHANNELS: WeakKeyDictionary = WeakKeyDictionary()
_DERIVED_CHANNELS_LOCK = threading.Lock()


def _derived_owner(client):
    """Key derived channels by the transport, including one held by a lease."""
    try:
        raw = object.__getattribute__(client, "_client")
    except AttributeError:
        return client
    return raw or client


def _lease_context(client):
    if isinstance(client, SSHLease):
        return (
            client,
            object.__getattribute__(client, "_generation"),
            _derived_owner(client),
        )
    if isinstance(client, _LeaseResource):
        lease = object.__getattribute__(client, "_lease")
        return (
            lease,
            object.__getattribute__(lease, "_generation"),
            _derived_owner(lease),
        )
    return (None, None, _derived_owner(client))


def _raw_derived_channel(channel):
    if isinstance(channel, _LeaseResource):
        return object.__getattribute__(channel, "_resource")
    return channel


def _forget_derived_channel(client, target) -> None:
    _, generation, owner = _lease_context(client)
    if owner is None or target is None:
        return
    with _DERIVED_CHANNELS_LOCK:
        try:
            entries = _DERIVED_CHANNELS.get(owner)
        except TypeError:
            return
        if not entries:
            return
        kept = [
            (entry_gen, ch)
            for entry_gen, ch in entries
            if not (
                entry_gen == generation
                and (ch is target or _raw_derived_channel(ch) is target)
            )
        ]
        if kept:
            _DERIVED_CHANNELS[owner] = kept
        else:
            _DERIVED_CHANNELS.pop(owner, None)


def _drop_generation_derived_channels(owner, generation: int) -> None:
    if owner is None:
        return
    with _DERIVED_CHANNELS_LOCK:
        try:
            entries = _DERIVED_CHANNELS.get(owner)
        except TypeError:
            return
        if not entries:
            return
        kept = [(entry_gen, ch) for entry_gen, ch in entries if entry_gen != generation]
        if kept:
            _DERIVED_CHANNELS[owner] = kept
        else:
            _DERIVED_CHANNELS.pop(owner, None)


def remember_derived_channel(client, channel) -> None:
    """Track an SFTP or session channel opened from a transport."""
    lease, generation, owner = _lease_context(client)
    if owner is None or channel is None:
        return
    if lease is not None:
        object.__getattribute__(lease, "_pool").assert_current(lease)
    with _DERIVED_CHANNELS_LOCK:
        try:
            channels = _DERIVED_CHANNELS.get(owner)
            if channels is None:
                channels = []
                _DERIVED_CHANNELS[owner] = channels
            channels.append((generation, channel))
        except TypeError:
            return


def close_derived_channels(client, *, _force: bool = False) -> None:
    """Close channels owned by this transport or active lease before transport close."""
    lease, generation, owner = _lease_context(client)
    if owner is None:
        return
    if lease is not None:
        try:
            object.__getattribute__(lease, "_pool").assert_current(lease)
        except SSHLeaseExpiredError:
            return
        with _DERIVED_CHANNELS_LOCK:
            try:
                entries = _DERIVED_CHANNELS.get(owner)
            except TypeError:
                return
            if not entries:
                return
            kept = []
            to_close = []
            for entry_gen, channel in list(entries):
                if entry_gen == generation:
                    to_close.append(channel)
                else:
                    kept.append((entry_gen, channel))
            if kept:
                _DERIVED_CHANNELS[owner] = kept
            else:
                _DERIVED_CHANNELS.pop(owner, None)
        for channel in to_close:
            with suppress(Exception):
                channel.close()
        return

    pool = getattr(owner, "_gms_lease_pool", None)
    if not _force and isinstance(pool, SSHConnectionPool) and not pool.authorize_raw_close(owner):
        return
    with _DERIVED_CHANNELS_LOCK:
        try:
            entries = _DERIVED_CHANNELS.pop(owner, ())
        except TypeError:
            return
    for _entry_gen, channel in list(entries):
        target = _raw_derived_channel(channel) if _force else channel
        with suppress(Exception):
            target.close()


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
        # Missing scope is not machine:controller. Callers that share a
        # machine-level lease pass that scope explicitly.
        str(config.get("authorization_scope") or ""),
        str(config.get("credential_version") or ""),
        _file_version(known_hosts_path()),
        fingerprint,
    )


class SSHLeaseExpiredError(RuntimeError):
    """A returned or retired checkout cannot access the pooled client."""


class SSHLease:
    """One checkout; derived SSH resources cannot outlive its authority."""

    __slots__ = ("_calls", "_children", "_client", "_generation", "_guard", "_pool")

    def __init__(self, client, generation: int, pool: SSHConnectionPool):
        object.__setattr__(self, "_client", client)
        object.__setattr__(self, "_generation", generation)
        object.__setattr__(self, "_pool", pool)
        object.__setattr__(self, "_guard", threading.RLock())
        object.__setattr__(self, "_calls", 0)
        object.__setattr__(self, "_children", {})

    def close(self):
        """Retire only this checkout, not a later borrower."""
        self._pool.discard(self)

    def _wrap(self, value):
        if isinstance(value, tuple):
            return tuple(self._wrap(item) for item in value)
        if isinstance(value, ChannelFile):
            # All three exec streams share one channel. Closing a stream is
            # not itself proof that the command channel was closed.
            channel = getattr(value, "channel", None)
            if isinstance(channel, Channel):
                self._children[id(channel)] = channel
        elif isinstance(value, (Channel, SFTPClient, SFTPFile)):
            self._children[id(value)] = value
        if isinstance(value, (Transport, Channel, ChannelFile, SFTPClient, SFTPFile)):
            return _LeaseResource(self, value)
        return value

    def _attribute(self, target, name):
        with self._guard:
            self._pool.assert_current(self)
            value = getattr(target, name)
            if not callable(value):
                return self._wrap(value)

        def invoke(*args, **kwargs):
            return self._invoke(target, name, value, *args, **kwargs)

        return invoke

    def _invoke(self, target, name, method, *args, **kwargs):
        with self._guard:
            self._pool.assert_current(self)
            object.__setattr__(self, "_calls", self._calls + 1)
        try:
            value = method(*args, **kwargs)
            with self._guard:
                self._pool.assert_current(self)
                if name in {"close", "__exit__"}:
                    self._children.pop(id(target), None)
                    _forget_derived_channel(self, target)
                return self._wrap(value)
        finally:
            with self._guard:
                object.__setattr__(self, "_calls", self._calls - 1)

    def _reusable(self):
        # Called with the lease guard held. An outstanding operation or
        # unclosed child requires retirement, never a new borrower.
        if self._calls:
            return False
        for child in self._children.values():
            if isinstance(child, SFTPClient):
                closed = getattr(getattr(child, "sock", None), "closed", False)
            elif isinstance(child, SFTPFile):
                closed = getattr(child, "_closed", False)
            else:
                closed = getattr(child, "closed", False)
            if closed is not True:
                return False
        return True

    def __getattr__(self, name):
        return self._attribute(self._client, name)

    def __setattr__(self, name, value):
        with self._guard:
            self._pool.assert_current(self)
            setattr(self._client, name, value)


class _LeaseResource:
    """Fence the concrete Paramiko child at attribute and invocation time."""

    __slots__ = ("_lease", "_resource")

    def __init__(self, lease, resource):
        object.__setattr__(self, "_lease", lease)
        object.__setattr__(self, "_resource", resource)

    def __getattr__(self, name):
        return self._lease._attribute(self._resource, name)

    def __setattr__(self, name, value):
        with self._lease._guard:
            self._lease._pool.assert_current(self._lease)
            setattr(self._resource, name, value)

    def close(self):
        if isinstance(self._resource, Transport):
            with self._lease._guard:
                self._lease._pool.assert_current(self._lease)
                self._lease.close()
            return
        return self._lease._attribute(self._resource, "close")()

    def __enter__(self):
        return self._lease._attribute(self._resource, "__enter__")()

    def __exit__(self, *args):
        return self._lease._attribute(self._resource, "__exit__")(*args)

    def __iter__(self):
        return self._lease._attribute(self._resource, "__iter__")()

    def __next__(self):
        return self._lease._attribute(self._resource, "__next__")()


def ssh_transport(connection):
    """Return the pooled transport behind a lease."""
    if isinstance(connection, SSHLease):
        return object.__getattribute__(connection, "_client")
    return connection


def close_ssh(client):
    """Close a transport only when this caller still owns it.

    A lease goes through ``discard``, which accepts only the checkout that
    still holds the current generation. A raw transport is closed only when
    the pool does not have it idle, checked out, or inside a health-check
    handoff. Retirement the pool has already taken out of circulation uses
    ``SSHConnectionPool._close_owned``.
    """
    if client is None:
        return
    if isinstance(client, SSHLease):
        client.close()
        return
    if isinstance(client, _LeaseResource):
        lease = object.__getattribute__(client, "_lease")
        resource = object.__getattribute__(client, "_resource")
        pool = object.__getattribute__(lease, "_pool")
        try:
            pool.assert_current(lease)
        except SSHLeaseExpiredError:
            return
        if isinstance(resource, Transport):
            lease.close()
        else:
            with suppress(Exception):
                client.close()
        return
    raw = client
    pool = getattr(raw, "_gms_lease_pool", None)
    if isinstance(pool, SSHConnectionPool) and not pool.authorize_raw_close(raw):
        return
    close_derived_channels(raw)
    try:
        with suppress(Exception):
            raw.close()
    finally:
        if isinstance(pool, SSHConnectionPool):
            pool.forget(raw)


class SSHConnectionPool:
    """One budget for idle, active, connecting and retiring pooled transports."""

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
        self._retiring = {}
        self._inflight = set()
        self._generations = WeakKeyDictionary()
        self._next_generation = 0
        self._closed = False

    def _occupied_locked(self):
        return (Counter(self._active.values()) + self._connecting
                + Counter(key[:3] for key, _, _ in self._idle.values()))

    def _retire_locked(self, identity):
        key, client, _ = self._idle.pop(identity)
        self._retiring[identity] = key[:3]
        return client

    def _expired_locked(self, now):
        return [self._retire_locked(identity)
                for identity, (_, _, deadline) in list(self._idle.items())
                if deadline <= now]

    def assert_current(self, lease: SSHLease) -> None:
        """Check ownership at the transport access and invocation boundary."""
        raw = ssh_transport(lease)
        generation = object.__getattribute__(lease, "_generation")
        with self._lock:
            if (object.__getattribute__(lease, "_pool") is not self
                    or raw not in self._active
                    or self._generations.get(raw) != generation):
                raise SSHLeaseExpiredError("SSH checkout is no longer active")

    def authorize_raw_close(self, raw) -> bool:
        """True when no checkout currently owns this transport."""
        with self._lock:
            return not (
                raw in self._active
                or id(raw) in self._idle
                or id(raw) in self._inflight
                or id(raw) in self._retiring
            )

    def _close_owned(self, client):
        """Close a transport this pool has already removed from reuse."""
        if client is None:
            return
        raw = ssh_transport(client)
        close_derived_channels(raw, _force=True)
        try:
            with suppress(Exception):
                raw.close()
        finally:
            self.forget(raw)
            with self._lock:
                self._retiring.pop(id(raw), None)
                self._inflight.discard(id(raw))

    def _close_retired(self, clients):
        # Do not perform SSH I/O while holding the pool lock. A retired slot
        # remains charged until close returns, including during concurrent prune.
        for client in clients:
            self._close_owned(client)

    def prune(self):
        with self._lock:
            clients = self._expired_locked(time.monotonic())
        self._close_retired(clients)

    def checkout(self, key, create, healthy, *, target=None):
        target = target if target is not None else (key[:3] if key else None)
        self.prune()
        client = None
        while True:
            with self._lock:
                if self._closed:
                    return None
                match = next((i for i, entry in reversed(self._idle.items())
                              if key is not None and entry[0] == key and entry[0][:3] == target), None)
                if match is not None:
                    _, client, _ = self._idle.pop(match)
                    self._inflight.add(id(client))
                    self._connecting[target] += 1
                    break
                occupied = self._occupied_locked() + Counter(self._retiring.values())
                if occupied[target] < self.per_target and sum(occupied.values()) < self.capacity:
                    self._connecting[target] += 1
                    break
                # Evict only idle transports; never take another caller's
                # active lease. All credential versions share a target budget.
                candidates = (i for i, entry in self._idle.items()
                              if occupied[target] < self.per_target or entry[0][:3] == target)
                victim = next(candidates, None)
                if victim is None:
                    return None
                retired = self._retire_locked(victim)
            self._close_retired([retired])

        try:
            if client is not None:
                try:
                    usable = healthy(client)
                except Exception:
                    usable = False
                if not usable:
                    self._close_owned(client)
                    client = None
            if client is None:
                client = create()
            with self._lock:
                if client is not None and not self._closed:
                    self._next_generation += 1
                    generation = self._next_generation
                    self._inflight.discard(id(client))
                    self._active[client] = target
                    self._generations[client] = generation
                    client._gms_lease_pool = self
                    return SSHLease(client, generation, self)
            self._close_owned(client)
            return None
        except BaseException:
            self._close_owned(client)
            raise
        finally:
            with self._lock:
                self._connecting[target] -= 1
                if not self._connecting[target]:
                    del self._connecting[target]

    def forget(self, client):
        """Discard accounting only after a caller closes a failed lease."""
        raw = ssh_transport(client)
        with self._lock:
            self._active.pop(raw, None)
            self._generations.pop(raw, None)
            self._idle.pop(id(raw), None)

    def discard(self, lease):
        """Retire a failed checkout atomically; stale leases have no authority."""
        if not isinstance(lease, SSHLease) or object.__getattribute__(lease, "_pool") is not self:
            return
        raw = ssh_transport(lease)
        generation = object.__getattribute__(lease, "_generation")
        with self._lock:
            if raw not in self._active or self._generations.get(raw) != generation:
                return
            target = self._active.pop(raw)
            self._generations.pop(raw, None)
            self._retiring[id(raw)] = target
        self._close_retired([raw])

    def release(self, client):
        """Return the lease that checkout issued.

        A raw transport, a stale generation, or a second return does not enter
        the idle set and does not displace the current borrower. An external
        client that was never checked out is closed instead of being pooled.
        Capacity stays in ``_occupied_locked``; returning an active lease only
        moves that same slot to idle.
        """
        if client is None:
            return
        raw = ssh_transport(client)
        generation = (
            object.__getattribute__(client, "_generation") if isinstance(client, SSHLease) else None
        )
        key = getattr(raw, "_gms_pool_key", None)
        identity = id(raw)
        now = time.monotonic()
        guard = client._guard if isinstance(client, SSHLease) else nullcontext()
        with guard, self._lock:
            active_target = self._active.get(raw)
            active = raw in self._active
            current_generation = self._generations.get(raw)
            expired = self._expired_locked(now)
            owns_active = (
                active
                and generation is not None
                and object.__getattribute__(client, "_pool") is self
                and generation == current_generation
            )
            if owns_active:
                self._active.pop(raw, None)
                if self._closed or not isinstance(key, tuple) or not client._reusable():
                    self._generations.pop(raw, None)
                    self._retiring[identity] = active_target
                    expired.append(raw)
                else:
                    _drop_generation_derived_channels(raw, generation)
                    raw._gms_lease_pool = self
                    self._idle[identity] = (key, raw, now + self.idle_seconds)
            elif (generation is not None or identity in self._idle
                  or identity in self._retiring or identity in self._inflight or active):
                pass
            else:
                self._generations.pop(raw, None)
                expired.append(raw)
        self._close_retired(expired)

    def close(self):
        with self._lock:
            self._closed = True
            clients = [self._retire_locked(identity) for identity in list(self._idle)]
        self._close_retired(clients)

    @property
    def closed(self):
        with self._lock:
            return self._closed

    @property
    def idle_count(self):
        with self._lock:
            return len(self._idle)
