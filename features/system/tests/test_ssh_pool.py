import asyncio
from unittest.mock import MagicMock, patch

from features.system.host.ssh import SSHAsyncManager, SSHManager
from foundation.ssh_runtime.pool import connection_pool_key, ssh_transport


def _park(manager, client, config):
    """Put a transport into the idle set through checkout, not an external return."""
    with patch.object(manager, "create_connection", return_value=client):
        leased = manager.get_connection(config)
    assert ssh_transport(leased) is client
    manager.return_connection(leased)


def test_failed_health_probe_closes_both_channel_and_client():
    manager = SSHManager(pool_size=1)
    pooled = MagicMock()
    pooled._gms_pool_key = connection_pool_key('host-a', 22, 'tester', {'password': 'secret'})
    channel = MagicMock()
    channel.exit_status_ready.return_value = True
    channel.recv_exit_status.return_value = 1
    stdout = MagicMock(channel=channel)
    pooled.exec_command.return_value = (MagicMock(), stdout, MagicMock())
    config = {'host': 'host-a', 'username': 'tester', 'password': 'secret'}
    _park(manager, pooled, config)
    with patch.object(manager, 'create_connection', return_value=None):
        assert manager.get_connection(config) is None
    channel.close.assert_called_once()
    pooled.close.assert_called_once()

def test_connection_pool_does_not_reuse_connection_for_another_host():
    manager = SSHManager(pool_size=2)
    pooled = MagicMock()
    pooled._gms_pool_key = connection_pool_key('host-a', 22, 'tester', {'password': 'secret'})
    _park(manager, pooled, {'host': 'host-a', 'username': 'tester', 'password': 'secret'})

    replacement = MagicMock()
    with patch.object(manager, 'create_connection', return_value=replacement) as create:
        result = manager.get_connection({'host': 'host-b', 'username': 'tester', 'password': 'secret'})

    assert ssh_transport(result) is replacement
    pooled.close.assert_not_called()
    pooled.exec_command.assert_not_called()
    create.assert_called_once()


def test_connection_pool_reuses_matching_healthy_connection():
    manager = SSHManager(pool_size=2)
    pooled = MagicMock()
    pooled._gms_pool_key = connection_pool_key('host-a', 22, 'tester', {'password': 'secret'})
    stdout = MagicMock()
    stdout.channel.recv_exit_status.return_value = 0
    pooled.exec_command.return_value = (MagicMock(), stdout, MagicMock())
    config = {'host': 'host-a', 'username': 'tester', 'password': 'secret'}
    _park(manager, pooled, config)

    with patch.object(manager, 'create_connection') as create:
        result = manager.get_connection(config)

    assert ssh_transport(result) is pooled
    create.assert_not_called()
    stdout.channel.close.assert_called_once()


def test_install_sshd_reports_failure_when_service_does_not_come_up():
    manager = SSHManager(pool_size=1)
    command = MagicMock(code=0, stdout="", stderr="")
    with (
        patch.object(manager, "check_sshd_installed", side_effect=[(False, ""), (False, "")]),
        patch.object(manager, "execute_command", return_value=command),
    ):
        result = manager.install_sshd(MagicMock(), {})

    assert result["success"] is False
    assert "未进入可查询状态" in result["error"]


def test_pool_health_check_matches_real_paramiko_contract():
    """P1 回归：健康检查不能给 recv_exit_status() 传 timeout。

    paramiko.Channel.recv_exit_status() 只接受 self；历史代码传了
    ``timeout=2``，真实连接上抛 TypeError 被当作死连接关闭，连接池
    复用路径永远失败。MagicMock 接受任意参数掩盖了该 bug——本测试
    用 spec=paramiko.Channel 绑定真实签名。
    """
    import paramiko

    manager = SSHManager(pool_size=2)
    pooled = MagicMock()
    pooled._gms_pool_key = connection_pool_key('host-a', 22, 'tester', {'password': 'secret'})
    channel = MagicMock(spec=paramiko.Channel)
    channel.recv_exit_status.return_value = 0
    stdout = MagicMock()
    stdout.channel = channel
    pooled.exec_command.return_value = (MagicMock(), stdout, MagicMock())
    config = {'host': 'host-a', 'username': 'tester', 'password': 'secret'}
    _park(manager, pooled, config)

    with patch.object(manager, 'create_connection') as create:
        result = manager.get_connection(config)

    # 复用成功且健康检查按真实 API 调用（无 timeout 参数）。
    assert ssh_transport(result) is pooled
    create.assert_not_called()
    channel.settimeout.assert_called_once_with(2.0)
    channel.recv_exit_status.assert_called_once_with()
    channel.close.assert_called_once_with()


def test_key_auth_falls_back_to_agent_and_default_keys_when_configured_key_is_missing():
    manager = SSHManager(pool_size=2)
    client = MagicMock()

    with (
        patch('features.system.host.ssh.paramiko.SSHClient', return_value=client),
        patch('foundation.ssh_runtime.connection.configure_strict_host_keys'),
        patch.object(manager, '_load_ssh_key', return_value=None),
    ):
        result = manager.create_connection({
            'host': 'host-a',
            'username': 'tester',
            'use_key_auth': True,
            'private_key_path': '/missing/gms_web_app_rsa',
        })

    assert result is client
    client.connect.assert_called_once_with(
        'host-a',
        port=22,
        username='tester',
        timeout=10,
        banner_timeout=10,
        auth_timeout=10,
        allow_agent=True,
        look_for_keys=True,
    )
    assert client._gms_pool_key is None


def test_async_connections_are_scoped_by_username():
    manager = SSHManager()
    facade = SSHAsyncManager(manager)
    first, second = MagicMock(), MagicMock()

    with (
        patch.object(manager, "create_connection", side_effect=[first, second]) as create,
        patch("features.system.host.ssh.ssh_executor.run_async", return_value=MagicMock()),
    ):
        asyncio.run(facade.execute_command_simple("host-a", "alice", "pw-a", "whoami"))
        asyncio.run(facade.execute_command_simple("host-a", "bob", "pw-b", "whoami"))

    assert [call.args[0]["username"] for call in create.call_args_list] == ["alice", "bob"]


def test_pool_credentials_and_ports_are_distinct():
    first = connection_pool_key("host-a", 2222, "alice", {"password": "pw"})
    assert first != connection_pool_key("host-a", 22, "alice", {"password": "pw"})
    assert first != connection_pool_key("host-a", 2222, "alice", {"password": "new"})
    assert first != connection_pool_key("host-a", 2222, "bob", {"password": "pw"})
    assert first != connection_pool_key("host-a", 2222, "alice", {
        "password": "pw", "authorization_scope": "other",
    })
    assert first != connection_pool_key("host-a", 2222, "alice", {
        "password": "pw", "authorization_scope": "machine:controller",
    })


def test_stream_reading_uses_stderr_api_for_stderr():
    """P1 回归：stderr 流必须走 recv_stderr/recv_stderr_ready。

    历史 _read_stream 无论 stdout/stderr 都读 channel.recv()，两个读取
    任务争抢同一个 stdout channel，stderr 日志错乱/丢失。
    """
    import paramiko

    from foundation.ssh_runtime.executor import ssh_executor

    channel = MagicMock(spec=paramiko.Channel)
    # ready 直到数据被消费；进程已退出（exit ready 恒真）。
    # 单循环实现会多次轮询 ready 标志，不能用有限次数的 side_effect 列表。
    channel.exit_status_ready.return_value = True
    channel.recv_ready.return_value = False
    stderr_pending = {"data": True}
    channel.recv_stderr_ready.side_effect = lambda: stderr_pending["data"]

    def _consume_stderr(_size):
        stderr_pending["data"] = False
        return b"boom\n"

    channel.recv_stderr.side_effect = _consume_stderr
    stderr = MagicMock()
    stderr.channel = channel
    stdout = MagicMock()
    stdout.channel = channel

    ssh = MagicMock()
    ssh.exec_command.return_value = (MagicMock(), stdout, stderr)

    logged = []

    async def capture_log(line, level):
        logged.append((line, level))

    async def run():
        return await ssh_executor.run_stream(
            ssh, "true", capture_log, timeout=5,
        )

    result = asyncio.run(run())
    channel.recv_stderr_ready.assert_called()
    channel.recv_stderr.assert_called_with(65536)
    channel.recv.assert_not_called()
    assert ("boom", "error") in logged
    assert result.stderr == "boom"


def test_stream_reading_uses_stdout_api_for_stdout():
    import paramiko

    from foundation.ssh_runtime.executor import ssh_executor

    channel = MagicMock(spec=paramiko.Channel)
    channel.exit_status_ready.return_value = True
    stdout_pending = {"data": True}

    def _consume_stdout(_size):
        stdout_pending["data"] = False
        return b"hello\n"

    channel.recv_ready.side_effect = lambda: stdout_pending["data"]
    channel.recv.side_effect = _consume_stdout
    channel.recv_stderr_ready.return_value = False
    stdout = MagicMock()
    stdout.channel = channel
    stderr = MagicMock()
    stderr.channel = channel

    ssh = MagicMock()
    ssh.exec_command.return_value = (MagicMock(), stdout, stderr)

    logged = []

    async def capture_log(line, level):
        logged.append((line, level))

    async def run():
        return await ssh_executor.run_stream(
            ssh, "true", capture_log, timeout=5,
        )

    result = asyncio.run(run())
    channel.recv.assert_called_with(65536)
    channel.recv_stderr.assert_not_called()
    assert ("hello", "info") in logged
    assert result.stdout == "hello"


def test_simple_exec_drains_output_before_exit_status():
    """P1 回归：大输出时先 recv_exit_status 可能永久等待（Paramiko
    官方警告），必须先 drain stdout/stderr 再取退出码。"""
    import features.system.host.ssh as mod

    calls = []

    class FakeChannel:
        def __init__(self):
            self._stdout = [b"out"]
            self._stderr = [b"err"]

        def recv_ready(self):
            return bool(self._stdout)

        def recv(self, _size):
            calls.append("recv:stdout")
            return self._stdout.pop(0) if self._stdout else b""

        def recv_stderr_ready(self):
            return bool(self._stderr)

        def recv_stderr(self, _size):
            calls.append("recv:stderr")
            return self._stderr.pop(0) if self._stderr else b""

        def exit_status_ready(self):
            return not self._stdout and not self._stderr

        def recv_exit_status(self):
            calls.append("exit_status")
            return 0

    class FakeStream:
        def __init__(self, channel):
            self.channel = channel

    ssh = MagicMock()
    channel = FakeChannel()
    ssh.exec_command.return_value = (
        MagicMock(), FakeStream(channel), FakeStream(channel),
    )

    async def run():
        manager = mod.SSHManager()
        with patch.object(manager, 'get_connection', return_value=ssh):
            return await mod.SSHAsyncManager(manager).execute_command_simple(
                'host-a', 'tester', 'pw', 'true',
            )

    result = asyncio.run(run())
    assert result.code == 0
    assert result.stdout == "out" and result.stderr == "err"
    # 退出码必须在两条流都 drain 完之后才获取。
    assert calls[-1] == "exit_status"
    assert "recv:stdout" in calls and "recv:stderr" in calls


def test_pool_health_check_is_bounded_when_exit_status_never_arrives():
    """paramiko's recv_exit_status() blocks forever when the remote
    never sends an exit status; the health check must poll
    exit_status_ready() with a deadline and treat the timeout as a dead
    connection instead of hanging the event loop."""
    import time as _time

    import paramiko

    manager = SSHManager(pool_size=2)
    pooled = MagicMock()
    pooled._gms_pool_key = connection_pool_key('host-a', 22, 'tester', {'password': 'secret'})
    channel = MagicMock(spec=paramiko.Channel)
    channel.exit_status_ready.return_value = False
    stdout = MagicMock()
    stdout.channel = channel
    pooled.exec_command.return_value = (MagicMock(), stdout, MagicMock())
    config = {'host': 'host-a', 'username': 'tester', 'password': 'secret'}
    _park(manager, pooled, config)

    started = _time.monotonic()
    replacement = MagicMock()
    with patch.object(manager, 'create_connection', return_value=replacement):
        result = manager.get_connection(config)

    elapsed = _time.monotonic() - started
    assert ssh_transport(result) is replacement
    # Health-check deadline (~3s) must be honoured, not infinite.
    assert elapsed < 10
    pooled.close.assert_called_once_with()


def test_pool_explicit_port_matches_connection_creation_and_isolates_targets():
    manager = SSHManager(pool_size=2)
    client = MagicMock()
    client.exec_command.return_value = (MagicMock(), MagicMock(), MagicMock())
    client.exec_command.return_value[1].channel.recv_exit_status.return_value = 0
    config = {'host': 'host-a:22', 'port': 2222, 'username': 'tester', 'password': 'secret'}
    with (
        patch('features.system.host.ssh.paramiko.SSHClient', return_value=client),
        patch('foundation.ssh_runtime.connection.configure_strict_host_keys'),
    ):
        assert manager.create_connection(config) is client
    assert client._gms_pool_key == connection_pool_key('host-a', 2222, 'tester', config)
    assert client.connect.call_args.kwargs['port'] == 2222
    with patch.object(manager, 'create_connection', return_value=client):
        leased = manager.get_connection(config)
    manager.return_connection(leased)
    with patch.object(manager, 'create_connection') as create:
        reused = manager.get_connection(config)
        assert ssh_transport(reused) is client
        create.assert_not_called()
    manager.return_connection(reused)
    with patch.object(manager, 'create_connection', return_value=None):
        assert manager.get_connection({**config, 'port': 2223}) is None
    client.close.assert_not_called()


def test_pool_does_not_reuse_different_username():
    manager = SSHManager(pool_size=2)
    client = MagicMock()
    config = {'host': 'host-a:2222', 'username': 'tester', 'password': 'secret'}
    client._gms_pool_key = connection_pool_key('host-a', 2222, 'tester', {'password': 'secret'})
    _park(manager, client, config)
    with patch.object(manager, 'create_connection', return_value=None):
        assert manager.get_connection({'host': 'host-a:2222', 'username': 'other'}) is None
    client.close.assert_not_called()
    client.exec_command.assert_not_called()


def test_ssh_failed_connection_closes_client():
    manager = SSHManager()
    client = MagicMock()
    client.connect.side_effect = OSError('offline')
    with (
        patch('features.system.host.ssh.paramiko.SSHClient', return_value=client),
        patch('foundation.ssh_runtime.connection.configure_strict_host_keys'),
    ):
        assert manager.create_connection({'host': 'host-a', 'username': 'tester', 'password': 'pw'}) is None
    client.close.assert_called_once_with()


def test_async_ssh_replaces_and_closes_inactive_connection():
    manager = SSHManager()
    stale, replacement = MagicMock(), MagicMock()
    config = {"host": "host-a:2222", "username": "tester", "password": "pw",
              "authorization_scope": "machine:windows-source", "health_probe": None}
    stale._gms_pool_key = connection_pool_key("host-a", 2222, "tester", config)
    stale.get_transport.return_value.is_active.return_value = True
    _park(manager, stale, config)
    stale.get_transport.return_value.is_active.return_value = False
    with patch.object(manager, "create_connection", return_value=replacement):
        assert ssh_transport(manager.get_connection(config)) is replacement
    stale.close.assert_called_once_with()


def test_async_ssh_failed_connection_closes_client():
    manager = SSHManager()
    client = MagicMock()
    client.connect.side_effect = OSError("offline")
    with (
        patch('features.system.host.ssh.paramiko.SSHClient', return_value=client),
        patch('foundation.ssh_runtime.connection.configure_strict_host_keys'),
    ):
        result = asyncio.run(SSHAsyncManager(manager).execute_command_simple(
            "host-a", "tester", "pw", "whoami"
        ))
    assert result.code == -1
    client.close.assert_called_once_with()
    assert manager.pool.idle_count == 0


def test_ssh_rejects_invalid_port_before_opening_client():
    with patch('features.system.host.ssh.paramiko.SSHClient') as client:
        assert SSHManager().create_connection({'host': 'host-a', 'port': 0}) is None
        assert SSHManager().get_connection({'host': 'host-a', 'port': 65536}) is None
        client.assert_not_called()


def test_changed_password_cannot_reuse_existing_authenticated_client():
    manager = SSHManager()
    first, second = MagicMock(), MagicMock()
    config = {"host": "host-a", "username": "tester", "password": "old"}
    first._gms_pool_key = connection_pool_key("host-a", 22, "tester", config)
    _park(manager, first, config)
    with patch.object(manager, "create_connection", return_value=second):
        assert ssh_transport(manager.get_connection({**config, "password": "new"})) is second
    first.exec_command.assert_not_called()
    manager.pool.close()
    first.close.assert_called_once()


def test_pool_capacity_and_idle_expiry():
    from foundation.ssh_runtime.pool import SSHConnectionPool
    pool = SSHConnectionPool(capacity=1, per_target=1, idle_seconds=10)
    first, second = MagicMock(), MagicMock()
    first._gms_pool_key = ("host-a", 22, "user", "old")
    second._gms_pool_key = ("host-b", 22, "user", "new")
    with patch("foundation.ssh_runtime.pool.time.monotonic", return_value=0):
        first_lease = pool.checkout(first._gms_pool_key, lambda: first, lambda _: True)
        pool.release(first_lease)
        second_lease = pool.checkout(second._gms_pool_key, lambda: second, lambda _: True)
        pool.release(second_lease)
    first.close.assert_called_once()
    with patch("foundation.ssh_runtime.pool.time.monotonic", return_value=11):
        pool.prune()
    second.close.assert_called_once()
    assert pool.idle_count == 0


def test_unreadable_explicit_key_does_not_fall_back_to_agent(tmp_path):
    path = tmp_path / "private_key"
    path.write_text("invalid SSH private key")
    manager = SSHManager()
    with patch("features.system.host.ssh.open_ssh_connection") as open_connection:
        result = manager.get_connection({
            "host": "host-a", "username": "tester", "use_key_auth": True, "private_key_path": str(path),
        })
    assert result is None
    open_connection.assert_not_called()


def test_pool_counts_connecting_leases_and_closes_late_results_after_shutdown():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from foundation.ssh_runtime.pool import SSHConnectionPool

    pool = SSHConnectionPool(capacity=1, per_target=1)
    ready, proceed = Event(), Event()
    client = MagicMock()

    def connect():
        ready.set()
        assert proceed.wait(3)
        return client

    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(pool.checkout, None, connect, lambda _: True, target=("host", 22, "user"))
        assert ready.wait(3)
        unexpected = MagicMock()
        assert pool.checkout(None, unexpected, lambda _: True, target=("other", 22, "user")) is None
        pool.close()
        proceed.set()
        assert pending.result(timeout=3) is None
    unexpected.assert_not_called()
    client.close.assert_called_once()
    assert pool.idle_count == 0


def test_pool_capacity_includes_idle_connections_and_evicts_before_open():
    from foundation.ssh_runtime.pool import SSHConnectionPool

    pool = SSHConnectionPool(capacity=1, per_target=1)
    first, second = MagicMock(), MagicMock()
    first._gms_pool_key = ("host-a", 22, "user", "old")
    second._gms_pool_key = ("host-b", 22, "user", "new")
    first_lease = pool.checkout(first._gms_pool_key, lambda: first, lambda _: True)
    assert ssh_transport(first_lease) is first
    pool.release(first_lease)

    def connect():
        first.close.assert_called_once()
        return second

    second_lease = pool.checkout(second._gms_pool_key, connect, lambda _: True)
    assert ssh_transport(second_lease) is second
    assert pool.idle_count == 0
    pool.release(second_lease)
    pool.close()
    second.close.assert_called_once()


def test_pool_target_budget_includes_all_credential_versions():
    from foundation.ssh_runtime.pool import SSHConnectionPool

    pool = SSHConnectionPool(capacity=4, per_target=1)
    old, new = MagicMock(), MagicMock()
    old._gms_pool_key = ("host", 22, "user", "old")
    new._gms_pool_key = ("host", 22, "user", "new")
    old_lease = pool.checkout(old._gms_pool_key, lambda: old, lambda _: True)
    assert ssh_transport(old_lease) is old
    unused = MagicMock()
    assert pool.checkout(new._gms_pool_key, unused, lambda _: True) is None
    unused.assert_not_called()
    pool.release(old_lease)

    def connect():
        old.close.assert_called_once()
        return new

    new_lease = pool.checkout(new._gms_pool_key, connect, lambda _: True)
    assert ssh_transport(new_lease) is new
    pool.release(new_lease)
    pool.close()


def test_pool_does_not_open_during_retired_transport_close():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from foundation.ssh_runtime.pool import SSHConnectionPool

    pool = SSHConnectionPool(capacity=1, per_target=1, idle_seconds=1)
    client = MagicMock()
    client._gms_pool_key = ("host", 22, "user", "key")
    closing, proceed = Event(), Event()

    def close():
        closing.set()
        assert proceed.wait(3)

    client.close.side_effect = close
    with patch("foundation.ssh_runtime.pool.time.monotonic", return_value=0):
        leased = pool.checkout(client._gms_pool_key, lambda: client, lambda _: True)
        pool.release(leased)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor, patch(
            "foundation.ssh_runtime.pool.time.monotonic", return_value=2,
        ):
            future = executor.submit(pool.prune)
            try:
                assert closing.wait(3)
                create = MagicMock()
                assert pool.checkout(("other", 22, "user"), create, lambda _: True) is None
                create.assert_not_called()
            finally:
                proceed.set()
            future.result(timeout=3)
    finally:
        proceed.set()
    assert pool.idle_count == 0


def test_stale_ssh_lease_cannot_release_the_current_borrower():
    from foundation.ssh_runtime.pool import SSHConnectionPool

    pool = SSHConnectionPool(capacity=2, per_target=2)
    client = MagicMock()
    key = ("host", 22, "user", "credential")
    client._gms_pool_key = key
    first = pool.checkout(key, lambda: client, lambda _: True)
    pool.release(first)
    second = pool.checkout(key, lambda: MagicMock(), lambda _: True)
    pool.release(first)
    pool.release(client)
    assert ssh_transport(second) is client
    assert pool.idle_count == 0
    pool.release(second)
    assert pool.idle_count == 1
    client.close.assert_not_called()


def test_stale_ssh_lease_cannot_close_current_or_idle_transport():
    from foundation.ssh_runtime.pool import SSHConnectionPool, close_ssh

    pool = SSHConnectionPool(capacity=1, per_target=1)
    client = MagicMock()
    key = ("host", 22, "user", "credential")
    client._gms_pool_key = key
    first = pool.checkout(key, lambda: client, lambda _: True)
    pool.release(first)
    close_ssh(first)
    assert pool.idle_count == 1
    second = pool.checkout(key, lambda: MagicMock(), lambda _: True)
    assert ssh_transport(second) is client
    first.close()
    close_ssh(first)
    client.close.assert_not_called()
    assert pool.checkout(key, lambda: MagicMock(), lambda _: True) is None
    close_ssh(second)
    second.close()
    pool.release(second)
    client.close.assert_called_once_with()
    assert pool.idle_count == 0
    replacement = MagicMock()
    assert ssh_transport(pool.checkout(key, lambda: replacement, lambda _: True)) is replacement


def test_raw_close_cannot_drop_idle_or_current_transport():
    from foundation.ssh_runtime.pool import SSHConnectionPool, close_ssh, ssh_transport

    pool = SSHConnectionPool(capacity=1, per_target=1)
    client = MagicMock()
    key = ("host", 22, "user", "credential")
    client._gms_pool_key = key
    first = pool.checkout(key, lambda: client, lambda _: True)
    pool.release(first)
    close_ssh(ssh_transport(first))
    assert pool.idle_count == 1
    client.close.assert_not_called()
    second = pool.checkout(key, lambda: MagicMock(), lambda _: True)
    assert ssh_transport(second) is client
    close_ssh(ssh_transport(second))
    client.close.assert_not_called()
    pool.release(second)
    assert pool.idle_count == 1
    client.close.assert_not_called()
