"""source_manage_api（「添加SDK」管理面）的守卫与流程测试。

TestClient + 中间件打桩认证（同 test_source_provider 模式）：
- human-only：agent_token 403、elevation 403（写路径）、dev/anonymous 语义；
- probe/注册/删除流程：SSH 与编译服务器配置打桩，验证命令构造、
  校验拒绝（路径不存在 / 无 git）、热重载被调用；
- list 接口的 live 校验与 mark_verified 落盘。
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from features.auth import CurrentUser
from features.sdk.source_user_store import (
    UserSourceStore,
    UserSourceStoreError,
)


_CLEANUPS: list = []


def _stub_secrets() -> None:
    def fake_encrypt(value: str) -> str:
        return "enc::" + value[::-1]

    def fake_decrypt(value: str) -> str:
        if not value.startswith("enc::"):
            raise ValueError("bad token")
        return value[len("enc::"):][::-1]

    patcher = mock.patch.multiple(
        "features.sdk.source_user_store",
        encrypt_secret=fake_encrypt,
        decrypt_secret=fake_decrypt,
    )
    patcher.start()
    _CLEANUPS.append(patcher.stop)


def tearDownModule():
    while _CLEANUPS:
        _CLEANUPS.pop()()


class _ManageApiHarness(unittest.TestCase):
    """公共脚手架：打桩 store / build_servers / settings。"""

    def setUp(self):
        _stub_secrets()
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store_path = self.root / "user_sources.json"
        self.store = UserSourceStore(self.store_path)
        # 编译服务器清单（env_password 口令来自测试环境变量）
        servers_path = self.root / "build_servers.json"
        servers_path.write_text(json.dumps({
            "servers": [{
                "id": "build-206", "name": "206", "host": "10.10.10.206",
                "port": 22, "username": "hcj", "backend": "ssh",
                "auth": {"type": "env_password", "env": "TEST_SDK_SSH_PW"},
                "workspace_root": "/home/hcj",
            }]
        }), encoding="utf-8")
        import features.sdk.source_manage_api as manage
        self.manage = manage
        fake_settings = mock.Mock()
        fake_settings.project_root = str(self.root)
        patchers = [
            mock.patch.object(manage, "build_servers_path", return_value=servers_path),
            mock.patch.object(manage, "settings", fake_settings),
            mock.patch.object(manage, "user_source_store", return_value=self.store),
        ]
        for patcher in patchers:
            patcher.start()
            _CLEANUPS.append(patcher.stop)

        self.app = FastAPI()

        @self.app.middleware("http")
        async def authenticate(request, call_next):
            role = request.headers.get("x-test-role", "human")
            method = request.headers.get("x-test-method", "session")
            elevated = request.headers.get("x-test-elevated", "1") == "1"
            owner = request.headers.get("x-test-owner", "owner-1")
            user = CurrentUser(
                id=owner if role != "agent" else f"agent:{owner}",
                username=owner,
                role=role if role != "agent" else "agent_service",
                resource_owner_id=owner,
                extra_permissions=frozenset({"sdk.read"}) if role == "agent" else frozenset(),
            )
            request.state.current_user = user
            request.state.auth_method = method
            request.state.is_elevated = elevated
            return await call_next(request)

        self.app.include_router(manage.router)
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)

    def _make_temp_git_repo(self, name: str = "repo") -> Path:
        """真实临时 git 仓（git init + 1 commit），供 local_git 源探测。"""
        import subprocess

        repo = self.root / "repos" / name
        repo.mkdir(parents=True)
        (repo / "README.md").write_text("temp repo\n", encoding="utf-8")
        for command in (
            ["git", "init", "-q"],
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
             "add", "README.md"],
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
             "commit", "-qm", "init"],
        ):
            subprocess.run(command, cwd=repo, check=True, timeout=60)
        return repo


class ManageApiGuardTests(_ManageApiHarness):
    def test_human_server_list_omits_private_auth_environment_name(self):
        response = self.client.get("/api/sdk/manage/servers")
        self.assertEqual(response.status_code, 200, response.text)
        servers = response.json()["data"]["servers"]
        self.assertEqual(len(servers), 1)
        self.assertEqual(servers[0]["auth_type"], "env_password")
        self.assertEqual(servers[0]["host"], "10.10.10.206")
        self.assertNotIn("auth_env", servers[0])
        self.assertNotIn("TEST_SDK_SSH_PW", response.text)
        # Internal helpers still receive the credential locator for SSH auth.
        self.assertEqual(self.manage._get_server("build-206")["auth_env"], "TEST_SDK_SSH_PW")

    def test_agent_token_cannot_read_servers(self):
        response = self.client.get(
            "/api/sdk/manage/servers",
            headers={"x-test-method": "agent_token"},
        )
        self.assertEqual(response.status_code, 403)

    def test_agent_token_cannot_register(self):
        response = self.client.post(
            "/api/sdk/manage/sources",
            json={"server_id": "build-206", "repo_root": "/sdk"},
            headers={"x-test-method": "agent_token"},
        )
        self.assertEqual(response.status_code, 403)

    def test_regular_human_can_manage_own_ssh_sources_with_explicit_password(self):
        headers = {"x-test-elevated": "0", "x-test-role": "user"}
        ok_probe = {
            "path_exists": True, "is_git_repo": True,
            "is_repo_workspace": False, "is_android_tree": False,
            "git_repo_count": 1, "summary": "Git 仓库",
        }
        with (
            mock.patch.object(self.manage, "_probe_via_target", return_value=ok_probe),
            mock.patch.object(self.manage, "reload_source_runtime", return_value="AVAILABLE"),
        ):
            created = self.client.post(
                "/api/sdk/manage/sources",
                json={
                    "provider": "ssh_git",
                    "source_id": "my-a17",
                    "target": "alice@10.10.10.206:22",
                    "password": "alice-own-password",
                    "repo_root": "/home/alice/a17",
                },
                headers=headers,
            )
            self.assertEqual(created.status_code, 200, created.text)
            fingerprint = created.json()["data"]["source"]["config_fingerprint"]
            updated = self.client.put(
                "/api/sdk/manage/sources/my-a17",
                json={
                    "android_version": "Android17",
                    "expected_config_fingerprint": fingerprint,
                },
                headers=headers,
            )
            self.assertEqual(updated.status_code, 200, updated.text)
            deleted = self.client.delete(
                "/api/sdk/manage/sources/my-a17", headers=headers
            )
            self.assertEqual(deleted.status_code, 200, deleted.text)

    def test_regular_human_blocked_from_local_git_and_host_credentials(self):
        repo = self._make_temp_git_repo("regular-blocked")
        headers = {"x-test-elevated": "0", "x-test-role": "user"}
        # 1. local_git 注册、探测与本机目录发现均需管理员提权
        self.assertEqual(
            self.client.post("/api/sdk/manage/discover-local", headers=headers).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/sdk/manage/probe",
                json={"provider": "local_git", "repo_root": str(repo)},
                headers=headers,
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/sdk/manage/sources",
                json={"provider": "local_git", "source_id": "host-repo", "repo_root": str(repo)},
                headers=headers,
            ).status_code,
            403,
        )
        # 2. ssh_git 空密码（试图借用 auth_env 或宿主 ~/.ssh/id_rsa）均需管理员提权
        self.assertEqual(
            self.client.post(
                "/api/sdk/manage/discover",
                json={"target": "hcq@10.10.10.206:22", "password": ""},
                headers=headers,
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/sdk/manage/probe",
                json={"provider": "ssh_git", "target": "hcq@10.10.10.206:22", "repo_root": "/sdk"},
                headers=headers,
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/sdk/manage/sources",
                json={"provider": "ssh_git", "target": "hcq@10.10.10.206:22", "repo_root": "/sdk"},
                headers=headers,
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/sdk/manage/sources/batch",
                json={"provider": "ssh_git", "target": "hcq@10.10.10.206:22", "repo_roots": ["/sdk"]},
                headers=headers,
            ).status_code,
            403,
        )
        # 3. 即使提供显式口令，非 build_servers.json 白名单主机也需管理员提权（防内网 SSH SSRF）
        self.assertEqual(
            self.client.post(
                "/api/sdk/manage/discover",
                json={"target": "alice@10.99.99.99:22", "password": "alice-own-password"},
                headers=headers,
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/sdk/manage/probe",
                json={
                    "provider": "ssh_git",
                    "target": "alice@10.99.99.99:22",
                    "password": "alice-own-password",
                    "repo_root": "/sdk",
                },
                headers=headers,
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/sdk/manage/sources",
                json={
                    "provider": "ssh_git",
                    "source_id": "unlisted-host",
                    "target": "alice@10.99.99.99:22",
                    "password": "alice-own-password",
                    "repo_root": "/sdk",
                },
                headers=headers,
            ).status_code,
            403,
        )

    def test_agent_token_cannot_update_or_delete(self):
        self.store.add(source_id="a16", repo_root="/sdk",
                       ssh_host="host", ssh_username="user")
        headers = {"x-test-method": "agent_token", "x-test-role": "agent"}
        put_resp = self.client.put(
            "/api/sdk/manage/sources/a16",
            json={"android_version": "Android16"},
            headers=headers,
        )
        self.assertEqual(put_resp.status_code, 403, put_resp.text)
        del_resp = self.client.delete(
            "/api/sdk/manage/sources/a16",
            headers=headers,
        )
        self.assertEqual(del_resp.status_code, 403, del_resp.text)
        self.assertEqual(self.store.get("a16")["android_version"], "")

    def test_per_user_isolation_across_manage_and_read_apis(self):
        import features.sdk.source_api as source_api
        import features.sdk.source_provider as sp
        from foundation.config.paths import sdk_user_sources_path

        repo_a = self._make_temp_git_repo("repo-a")
        repo_b = self._make_temp_git_repo("repo-b")
        stores: dict[str, UserSourceStore] = {}

        def store_for_owner(owner_id=None):
            key = str(owner_id or "anonymous")
            if key not in stores:
                stores[key] = UserSourceStore(sdk_user_sources_path(self.root, key))
            return stores[key]

        ok_probe = {
            "path_exists": True, "is_git_repo": True,
            "is_repo_workspace": False, "is_android_tree": False,
            "git_repo_count": 1, "summary": "Git 仓库",
        }
        self.app.include_router(source_api.router)
        with (
            mock.patch.object(self.manage, "user_source_store", side_effect=store_for_owner),
            mock.patch.object(self.manage, "_probe_via_target", return_value=ok_probe),
            mock.patch.object(sp, "user_source_store", side_effect=store_for_owner),
            mock.patch("foundation.security.secrets.derive_application_key", return_value=b"test-key"),
        ):
            sp.initialize_source_runtime({})
            hdr_a = {"x-test-owner": "alice", "x-test-role": "user", "x-test-elevated": "0"}
            hdr_b = {"x-test-owner": "bob", "x-test-role": "user", "x-test-elevated": "0"}
            hdr_agent_a = {
                "x-test-owner": "alice",
                "x-test-role": "agent",
                "x-test-method": "agent_token",
            }

            # Alice registers a personal ssh_git source with her own password
            res_a = self.client.post(
                "/api/sdk/manage/sources",
                json={
                    "provider": "ssh_git", "source_id": "shared-name",
                    "target": "alice@10.10.10.206:22", "password": "alice-pw",
                    "repo_root": str(repo_a),
                },
                headers=hdr_a,
            )
            self.assertEqual(res_a.status_code, 200, res_a.text)

            # Bob sees empty manage list & empty read catalog, and cannot delete Alice's source
            self.assertEqual(
                self.client.get("/api/sdk/manage/sources", headers=hdr_b).json()["data"]["sources"],
                [],
            )
            self.assertEqual(
                self.client.get("/api/sdk/sources", headers=hdr_b).json()["data"]["sources"],
                [],
            )
            self.assertEqual(
                self.client.delete("/api/sdk/manage/sources/shared-name", headers=hdr_b).status_code,
                404,
            )

            # Bob can register his own source with the same source_id
            res_b = self.client.post(
                "/api/sdk/manage/sources",
                json={
                    "provider": "ssh_git", "source_id": "shared-name",
                    "target": "bob@10.10.10.206:22", "password": "bob-pw",
                    "repo_root": str(repo_b),
                },
                headers=hdr_b,
            )
            self.assertEqual(res_b.status_code, 200, res_b.text)
            self.assertNotEqual(
                stores["alice"].get("shared-name")["repo_root"],
                stores["bob"].get("shared-name")["repo_root"],
            )

            # Alice's agent token reads Alice's catalog (not Bob's), but gets 403 on manage API
            agent_catalog = self.client.get("/api/sdk/sources", headers=hdr_agent_a)
            self.assertEqual(agent_catalog.status_code, 200, agent_catalog.text)
            self.assertEqual(
                [item["source_id"] for item in agent_catalog.json()["data"]["sources"]],
                ["shared-name"],
            )
            self.assertEqual(
                self.client.get("/api/sdk/manage/sources", headers=hdr_agent_a).status_code,
                403,
            )

    def test_unknown_server_404(self):
        response = self.client.post(
            "/api/sdk/manage/probe",
            json={"server_id": "nope", "repo_root": "/sdk"},
        )
        self.assertEqual(response.status_code, 404)


class ManageApiFlowTests(_ManageApiHarness):
    def _patch_ssh(self, stdout="", code=0):
        """打桩 features.system.SSHManager（manage API 经延迟 import 取用）。"""
        from features import system as ssh_module

        result = mock.Mock(stdout=stdout, stderr="", code=code, timed_out=False)
        instance = mock.MagicMock()
        ssh_client = mock.MagicMock()
        instance.create_connection.return_value = ssh_client
        instance.execute_command.return_value = result
        return mock.patch.object(ssh_module, "SSHManager", return_value=instance)

    def test_probe_reports_git_workspace(self):
        with self._patch_ssh(stdout="DIR_OK\nREPO_OK\nSUB_GIT_OK\n"):
            response = self.client.post(
                "/api/sdk/manage/probe",
                json={"server_id": "build-206", "repo_root": "/home/hcj/6_A16"},
            )
        self.assertEqual(response.status_code, 200)
        probe = response.json()["data"]["probe"]
        self.assertTrue(probe["path_exists"])
        self.assertTrue(probe["has_sub_git_repo"])
        self.assertIn("repo 工作区", probe["summary"])

    def test_probe_timeout_is_502_not_missing_path(self):
        """SSH 超时（code=-1/timed_out）必须 502，不能误报「路径不存在」。"""
        result = mock.Mock(stdout="", stderr="", code=-1, timed_out=True)
        instance = mock.MagicMock()
        instance.create_connection.return_value = mock.MagicMock()
        instance.execute_command.return_value = result
        from features import system as ssh_module

        with mock.patch.object(ssh_module, "SSHManager", return_value=instance), \
                mock.patch.object(
                    self.manage, "_resolve_password_by_target",
                    return_value="pw",
                ):
            response = self.client.post(
                "/api/sdk/manage/probe",
                json={"provider": "ssh_git", "target": "hcq@10.0.0.9",
                      "repo_root": "/home/hcq/6_A16"},
            )
        self.assertEqual(response.status_code, 502)
        self.assertIn("已自动重试仍超时", response.json()["error"])
        # 超时自动重试一次：execute_command 被调用 1+重试 次。
        self.assertEqual(instance.execute_command.call_count, 2)

    def test_probe_timeout_retry_recovers(self):
        """偶发超时自动重试后成功：用户不感知，探测正常返回。"""
        from features import system as ssh_module

        timeout_result = mock.Mock(stdout="", stderr="", code=-1, timed_out=True)
        ok_result = mock.Mock(
            stdout="DIR_OK\nREPO_OK\nSUB_GIT_OK\n", stderr="", code=0, timed_out=False,
        )
        instance = mock.MagicMock()
        instance.create_connection.return_value = mock.MagicMock()
        instance.execute_command.side_effect = [timeout_result, ok_result]
        with mock.patch.object(ssh_module, "SSHManager", return_value=instance), \
                mock.patch.object(
                    self.manage, "_resolve_password_by_target",
                    return_value="pw",
                ):
            response = self.client.post(
                "/api/sdk/manage/probe",
                json={"provider": "ssh_git", "target": "hcq@10.0.0.9",
                      "repo_root": "/home/hcq/6_A16"},
            )
        self.assertEqual(response.status_code, 200)
        probe = response.json()["data"]["probe"]
        self.assertTrue(probe["path_exists"])
        self.assertTrue(probe["has_sub_git_repo"])

    def test_probe_rejects_missing_path(self):
        with self._patch_ssh(stdout="SUB_GIT_OK\n"):
            response = self.client.post(
                "/api/sdk/manage/probe",
                json={"server_id": "build-206", "repo_root": "/home/hcj/gone"},
            )
        self.assertEqual(response.status_code, 200)
        probe = response.json()["data"]["probe"]
        self.assertFalse(probe["path_exists"])

    def test_probe_rejects_traversal(self):
        response = self.client.post(
            "/api/sdk/manage/probe",
            json={"server_id": "build-206", "repo_root": "/a/../etc"},
        )
        self.assertEqual(response.status_code, 400)

    def test_derive_source_id_preserves_case(self):
        """目录名派生 source_id 必须保留原始大小写（7_Android17_1017）。"""
        derive = self.manage._derive_source_id
        self.assertEqual(derive("/home/hcj/7_Android17_1017"), "7_Android17_1017")
        self.assertEqual(derive("/home/hcj/6_SDK-AOSP_v2.1/"), "6_SDK-AOSP_v2-1")
        # 非法字符仍被清洗，空结果回退 "sdk"。
        self.assertEqual(derive("/home/hcj/###"), "sdk")

    def test_guess_android_version(self):
        guess = self.manage.guess_android_version
        self.assertEqual(guess("/home/hcj/7_Android17_1017"), "Android17")
        self.assertEqual(guess("/home/hcj/android-16-bp2a"), "Android16")
        self.assertEqual(guess("/home/hcj/AOSP_15_workspace"), "Android15")
        self.assertEqual(guess("/home/hcj/aosp_android_14.0.0_r1"), "Android14")
        # 无 Android/aosp 字样不猜：0623 等日期/编号不得误判成版本。
        self.assertEqual(guess("/home/hcj/6_Android16_0623"), "Android16")
        self.assertEqual(guess("/home/hcj/my_project_0623"), "")
        self.assertEqual(guess("/home/hcj/backup_2024"), "")

    def test_register_rejects_path_without_git(self):
        with self._patch_ssh(stdout="DIR_OK\n0\n"):
            response = self.client.post(
                "/api/sdk/manage/sources",
                json={"server_id": "build-206", "repo_root": "/home/hcj/empty"},
            )
        self.assertEqual(response.status_code, 422)
        self.assertIn("git", response.json()["error"])

    def test_register_adds_source_and_reloads(self):
        with self._patch_ssh(stdout="DIR_OK\nREPO_OK\nSUB_GIT_OK\n"), \
                mock.patch.object(self.manage, "reload_source_runtime") as reload:
            reload.return_value = "AVAILABLE"
            response = self.client.post(
                "/api/sdk/manage/sources",
                json={
                    "server_id": "build-206",
                    "repo_root": "/home/hcj/6_Android16_0623",
                    "password": "one-shot-pw",
                },
            )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()["data"]["source"]
        self.assertEqual(payload["source_id"], "6_Android16_0623")
        self.assertEqual(payload["registry_state"], "AVAILABLE")
        self.assertNotIn("ssh_password_enc", payload)
        reload.assert_called_once()
        # 口令加密落盘，明文不出现
        raw = self.store_path.read_text(encoding="utf-8")
        self.assertNotIn("one-shot-pw", raw)
        self.assertIn("ssh_password_enc", raw)
        self.assertEqual(self.store.get_password("6_Android16_0623"), "one-shot-pw")

    def test_delete_removes_and_reloads(self):
        self.store.add(
            source_id="a16",
            repo_root="/sdk",
            ssh_host="10.10.10.206",
            ssh_port=22,
            ssh_username="hcj",
            ssh_password="p",
        )
        with mock.patch.object(self.manage, "reload_source_runtime") as reload:
            reload.return_value = "AVAILABLE"
            response = self.client.delete("/api/sdk/manage/sources/a16")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["registry_state"], "AVAILABLE")
        with self.assertRaises(UserSourceStoreError):
            self.store.get("a16")

    def test_registration_survives_reload_failure(self):
        with (
            self._patch_ssh(stdout="DIR_OK\nREPO_OK\nSUB_GIT_OK\n"),
            mock.patch.object(
                self.manage, "reload_source_runtime",
                side_effect=RuntimeError("reload unavailable"),
            ) as reload,
        ):
            response = self.client.post(
                "/api/sdk/manage/sources",
                json={"server_id": "build-206", "repo_root": "/home/hcj/sdk-kept"},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["success"])
        self.assertFalse(response.json()["data"]["runtime_reload_ok"])
        self.assertEqual(response.json()["data"]["source"]["registry_state"], "RELOAD_FAILED")
        self.assertIn("已保存", response.json()["warning"])
        self.assertEqual(self.store.get("sdk-kept")["repo_root"], "/home/hcj/sdk-kept")
        self.assertEqual(reload.call_count, 2)

    def test_deletion_survives_reload_failure(self):
        self.store.add(
            source_id="to-delete", repo_root="/sdk",
            ssh_host="10.10.10.206", ssh_username="hcj",
        )
        with mock.patch.object(self.manage, "reload_source_runtime",
                               side_effect=RuntimeError("reload unavailable")) as reload:
            response = self.client.delete("/api/sdk/manage/sources/to-delete")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["data"]["runtime_reload_ok"])
        self.assertTrue(response.json()["data"]["deleted"])
        with self.assertRaises(UserSourceStoreError):
            self.store.get("to-delete")
        self.assertEqual(reload.call_count, 2)

    def test_delete_unknown_404(self):
        response = self.client.delete("/api/sdk/manage/sources/ghost")
        self.assertEqual(response.status_code, 404)


    def test_update_version_and_revision_preserves_password(self):
        """版本和 revision 只修改记录，不探测 SSH、不重建源 ID/口令。"""
        self.store.add(
            source_id="7_Android17_1017", repo_root="/home/hcq/7_Android17_1017",
            ssh_host="10.10.10.206", ssh_port=22, ssh_username="hcq",
            ssh_password="secret-pw", android_version="Android16",
        )
        before = self.store.get("7_Android17_1017")
        with mock.patch.object(self.manage, "_run_remote_probe") as probe, \
                mock.patch.object(self.manage, "reload_source_runtime", return_value="AVAILABLE") as reload:
            response = self.client.put(
                "/api/sdk/manage/sources/7_Android17_1017",
                json={
                    "android_version": "Android17",
                    "default_revision": "android-17",
                    "expected_config_fingerprint": before["config_fingerprint"],
                },
            )
        self.assertEqual(response.status_code, 200, response.text)
        probe.assert_not_called()
        reload.assert_called_once()
        record = self.store.get("7_Android17_1017")
        self.assertEqual(record["source_id"], before["source_id"])
        self.assertEqual(record["repo_root"], before["repo_root"])
        self.assertEqual(record["android_version"], "Android17")
        self.assertEqual(record["default_revision"], "android-17")
        self.assertEqual(self.store.get_password(record["source_id"]), "secret-pw")
        self.assertNotIn("ssh_password_enc", response.json()["data"]["source"])
        self.assertNotIn("secret-pw", response.text)

    def test_update_rejects_stale_form_and_immutable_fields(self):
        self.store.add(source_id="id-1", repo_root="/sdk", ssh_host="host",
                       ssh_username="user", ssh_password="secret")
        original = self.store.get("id-1")
        with mock.patch.object(self.manage, "reload_source_runtime", return_value="AVAILABLE"):
            first = self.client.put(
                "/api/sdk/manage/sources/id-1",
                json={"android_version": "Android17",
                      "expected_config_fingerprint": original["config_fingerprint"]},
            )
        self.assertEqual(first.status_code, 200)
        stale = self.client.put(
            "/api/sdk/manage/sources/id-1",
            json={"android_version": "Android16",
                  "expected_config_fingerprint": original["config_fingerprint"]},
        )
        self.assertEqual(stale.status_code, 409)
        illegal = self.client.put(
            "/api/sdk/manage/sources/id-1",
            json={"source_id": "renamed"},
        )
        self.assertEqual(illegal.status_code, 422)
        self.assertEqual(self.store.get("id-1")["android_version"], "Android17")

    def test_update_location_reprobes_and_resets_verification(self):
        self.store.add(source_id="a16", repo_root="/sdk/old", ssh_host="old-host",
                       ssh_username="user", ssh_password="old-pw")
        self.store.mark_verified("a16", ok=True)
        with mock.patch.object(
            self.manage, "_run_remote_probe", return_value=("DIR_OK\nREPO_OK\nSUB_GIT_OK\n", 0)
        ) as probe, mock.patch.object(
            self.manage, "_resolve_password_by_target", return_value="new-pw"
        ), mock.patch.object(
            self.manage, "reload_source_runtime", return_value="AVAILABLE"
        ):
            response = self.client.put(
                "/api/sdk/manage/sources/a16",
                json={
                    "target": "user@new-host:2222",
                    "repo_root": "/sdk/new",
                    "expected_config_fingerprint": self.store.get("a16")["config_fingerprint"],
                },
            )
        self.assertEqual(response.status_code, 200, response.text)
        probe.assert_called()
        record = self.store.get("a16")
        self.assertEqual(record["ssh_host"], "new-host")
        self.assertEqual(record["ssh_port"], 2222)
        self.assertEqual(record["repo_root"], "/sdk/new")
        self.assertEqual(self.store.get_password("a16"), "new-pw")
        self.assertNotIn("last_verified_at", record)

    def test_edit_port_does_not_reuse_other_endpoint_credentials(self):
        original = self.store.add(source_id="port-edit", repo_root="/sdk", ssh_host="10.10.10.206",
                                  ssh_username="hcj", ssh_password="fixture-original")
        with mock.patch.dict("os.environ", TEST_SDK_SSH_PW="fixture-env"), mock.patch.object(
            self.manage, "_run_remote_probe", return_value=("DIR_OK\nREPO_OK\n", 0)
        ) as probe, mock.patch.object(self.manage, "reload_source_runtime", return_value="AVAILABLE"):
            response = self.client.put("/api/sdk/manage/sources/port-edit", json={
                "target": "hcj@10.10.10.206:2222",
                "expected_config_fingerprint": original["config_fingerprint"],
            })
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(probe.call_args.kwargs["port"], 2222)
            self.assertEqual(probe.call_args.kwargs["password"], "")
            self.assertEqual(self.store.get_password("port-edit"), "")
            probe.reset_mock()
            stale = self.client.put("/api/sdk/manage/sources/port-edit", json={
                "repo_root": "/sdk/moved", "expected_config_fingerprint": original["config_fingerprint"],
            })
            self.assertEqual(stale.status_code, 409)
            probe.assert_not_called()

    def test_edit_probes_with_credentials_from_the_original_snapshot(self):
        original = self.store.add(source_id="concurrent", repo_root="/sdk", ssh_host="original",
                                  ssh_username="user", ssh_password="fixture-first")
        read = self.store.get

        def migrate_after_read(source_id, **kwargs):
            snapshot = read(source_id, **kwargs)
            self.store.update(source_id, fields={"ssh_host": "updated", "ssh_password": "fixture-second"},
                              expected_fingerprint=snapshot["config_fingerprint"])
            return snapshot

        with mock.patch.object(self.store, "get", side_effect=migrate_after_read), mock.patch.object(
            self.manage, "_run_remote_probe", return_value=("DIR_OK\nREPO_OK\n", 0)
        ) as probe:
            response = self.client.put("/api/sdk/manage/sources/concurrent", json={
                "repo_root": "/sdk/moved", "expected_config_fingerprint": original["config_fingerprint"],
            })
        self.assertEqual(response.status_code, 409)
        self.assertEqual(probe.call_args.kwargs["host"], "original")
        self.assertEqual(probe.call_args.kwargs["password"], "fixture-first")
        self.assertEqual(self.store.get("concurrent")["repo_root"], "/sdk")

    def test_update_missing_path_keeps_previous_record(self):
        self.store.add(source_id="local", provider="local_git", repo_root="/sdk/old")
        with mock.patch.object(self.manage, "_probe_local_path", return_value={
            "path_exists": False, "summary": "路径不存在",
        }):
            response = self.client.put(
                "/api/sdk/manage/sources/local",
                json={
                    "repo_root": "/sdk/missing",
                    "expected_config_fingerprint": self.store.get("local")["config_fingerprint"],
                },
            )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.store.get("local")["repo_root"], "/sdk/old")



    def test_update_committed_but_reload_failed_is_not_reported_as_failed_save(self):
        self.store.add(source_id="reload-edit", provider="local_git", repo_root="/sdk")
        before = self.store.get("reload-edit")
        with mock.patch.object(
            self.manage, "reload_source_runtime",
            side_effect=RuntimeError("internal-secret-should-not-leak"),
        ):
            response = self.client.put(
                "/api/sdk/manage/sources/reload-edit",
                json={
                    "android_version": "Android17",
                    "expected_config_fingerprint": before["config_fingerprint"],
                },
            )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertTrue(payload["success"])
        self.assertFalse(payload["data"]["runtime_reload_ok"])
        self.assertEqual(payload["data"]["source"]["registry_state"], "RELOAD_FAILED")
        self.assertIn("已保存", payload["warning"])
        self.assertNotIn("internal-secret-should-not-leak", response.text)
        stored = self.store.get("reload-edit")
        self.assertEqual(stored["android_version"], "Android17")
        self.assertNotEqual(stored["config_fingerprint"], before["config_fingerprint"])

    def test_update_reload_recovers_on_one_transient_failure(self):
        self.store.add(source_id="recover-edit", provider="local_git", repo_root="/sdk")
        old = self.store.get("recover-edit")
        with mock.patch.object(
            self.manage, "reload_source_runtime",
            side_effect=[OSError("temporary reload problem"), "AVAILABLE"],
        ) as reload_runtime:
            response = self.client.put(
                "/api/sdk/manage/sources/recover-edit",
                json={
                    "android_version": "Android17",
                    "expected_config_fingerprint": old["config_fingerprint"],
                },
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["data"]["runtime_reload_ok"])
        self.assertEqual(response.json()["data"]["source"]["registry_state"], "AVAILABLE")
        self.assertEqual(reload_runtime.call_count, 2)
        self.assertEqual(self.store.get("recover-edit")["android_version"], "Android17")
        self.assertNotIn("temporary reload problem", response.text)

    def test_update_requires_fresh_config_fingerprint(self):
        self.store.add(source_id="fingerprint-required", provider="local_git", repo_root="/sdk")
        original = self.store.get("fingerprint-required")
        response = self.client.put(
            "/api/sdk/manage/sources/fingerprint-required",
            json={"android_version": "Android17"},
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.store.get("fingerprint-required"), original)


class DiscoverTests(_ManageApiHarness):
    def test_parse_discover_drops_git_and_sub_lines(self):
        """2026-11-15 收紧：裸 .git 仓（GIT/SUB）不再列为 SDK 候选。

        gms_tools 这类 CI 工具仓曾被误列成 SDK；SDK 检索对它们跑全量子仓
        枚举纯属浪费。旧命令的 GIT/SUB 输出（老格式兼容）同样丢弃。
        """
        candidates = self.manage._parse_discover(
            "GIT|/home/builder/sdk\nSUB|/home/builder/work/sdk\n"
        )
        self.assertEqual(candidates, [])
        # repo 工作区与 Android 源码树仍然保留。
        candidates = self.manage._parse_discover(
            "HOME|/home/builder\n"
            "REPO|/home/builder/aosp\n"
            "ANDROID|/home/builder/single-aosp\n"
            "GIT|/home/builder/gms_tools\n"
        )
        self.assertEqual(
            [(item["kind"], item["path"]) for item in candidates],
            [("REPO", "/home/builder/aosp"),
             ("ANDROID", "/home/builder/single-aosp")],
        )

    def test_parse_target_formats(self):
        parse = self.manage._parse_target
        self.assertEqual(
            parse("hcq@10.10.10.206"),
            {"host": "10.10.10.206", "port": 22, "username": "hcq"},
        )
        self.assertEqual(
            parse("hcq@10.10.10.206:2222"),
            {"host": "10.10.10.206", "port": 2222, "username": "hcq"},
        )
        for bad in ("", "10.10.10.206", "a@b@c", "user@ho st", "user@host:99999"):
            with self.assertRaises(UserSourceStoreError):
                parse(bad)

    def test_discover_lists_repo_workspaces(self):
        stdout = (
            "HOME|/home/hcj\n"
            "REPO|/home/hcj/6_Android16_0623\n"
            "ANDROID|/home/hcj/single-tree\n"
            "SUB|/home/hcj/single-project\n"  # 裸 .git 仓：2026-11-15 起丢弃
            "junk\n"
        )
        with mock.patch.object(
            self.manage, "_run_remote_probe", return_value=(stdout, 0)
        ), mock.patch.object(
            self.manage, "_resolve_password_by_target", return_value="pw"
        ):
            response = self.client.post(
                "/api/sdk/manage/discover", json={"target": "hcq@10.0.0.9"}
            )
        self.assertEqual(response.status_code, 200, response.text)
        candidates = response.json()["data"]["candidates"]
        self.assertEqual(candidates[0]["kind"], "REPO")
        self.assertEqual(candidates[0]["path"], "/home/hcj/6_Android16_0623")
        self.assertIn("repo 工作区", candidates[0]["kind_label"])
        # ANDROID 是 Android 源码树（单仓，含 build/envsetup.sh）。
        android = next(item for item in candidates if item["kind"] == "ANDROID")
        self.assertEqual(android["path"], "/home/hcj/single-tree")
        self.assertIn("Android 源码树", android["kind_label"])
        # SUB/GIT 不再出现。
        self.assertEqual({item["kind"] for item in candidates}, {"REPO", "ANDROID"})

    def test_discover_keeps_nested_home_and_drops_git(self):
        """嵌套 home（/data/users/x）的一级目录有 4 个斜杠，不能误剪；
        裸 git 仓即使一层深也不再列为候选（2026-11-15 收紧）。"""
        stdout = (
            "HOME|/data/users/hcq\n"
            "GIT|/data/users/hcq/my-project\n"       # 裸 .git：丢弃
            "REPO|/data/users/hcq/aosp\n"            # repo 工作区：保留
            "ANDROID|/data/users/hcq/kernel\n"       # Android 树：保留
            "SUB|/data/users/hcq/aosp/deep/extra\n"  # 深层 + 非候选类型：剪掉
        )
        with mock.patch.object(
            self.manage, "_run_remote_probe", return_value=(stdout, 0)
        ), mock.patch.object(
            self.manage, "_resolve_password_by_target", return_value="pw"
        ):
            response = self.client.post(
                "/api/sdk/manage/discover", json={"target": "hcq@10.0.0.9"}
            )
        self.assertEqual(response.status_code, 200, response.text)
        candidates = response.json()["data"]["candidates"]
        kinds = {(item["kind"], item["path"]) for item in candidates}
        self.assertIn(("REPO", "/data/users/hcq/aosp"), kinds)
        self.assertIn(("ANDROID", "/data/users/hcq/kernel"), kinds)
        self.assertNotIn(("GIT", "/data/users/hcq/my-project"), kinds)
        self.assertNotIn(("SUB", "/data/users/hcq/aosp/deep/extra"), kinds)

    def test_discover_command_executes_and_marks_candidates(self):
        """真实执行 _discover_command：repo 工作区与 Android 源码树必须被
        识别（含空格路径），裸 .git 仓不再产出候选行（2026-11-15 收紧）。

        这是评审要求的 shell 集成测试——只检查命令字符串挡不住
        转义回归（历史上 GIT 行的 \" 转义让候选类型静默丢失）。"""
        import subprocess

        home = self.root / "remote-home"
        git_repo = home / "my repo"
        (git_repo / ".git").mkdir(parents=True)
        repo_ws = home / "6_A16"
        (repo_ws / ".repo").mkdir(parents=True)
        (repo_ws / ".repo" / "manifest.xml").write_text("<manifest/>")
        android_tree = home / "single aosp"
        (android_tree / "build" / "make").mkdir(parents=True)
        (android_tree / "build" / "make" / "envsetup.sh").write_text("#!/bin/sh\n")
        stdout = subprocess.run(
            ["bash", "-c", self.manage._discover_command()],
            env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
            capture_output=True, text=True, timeout=60, check=True,
        ).stdout
        candidates = {item["path"]: item["kind"]
                      for item in self.manage._parse_discover(stdout)}
        self.assertEqual(candidates.get(str(repo_ws)), "REPO")
        self.assertEqual(candidates.get(str(android_tree)), "ANDROID")
        # 裸 .git 仓不再被列为候选。
        self.assertNotIn(str(git_repo), candidates)

    def test_discover_requires_target(self):
        response = self.client.post("/api/sdk/manage/discover", json={})
        self.assertEqual(response.status_code, 400)

    def test_discover_empty_result_404(self):
        with mock.patch.object(
            self.manage, "_run_remote_probe", return_value=("", 0)
        ), mock.patch.object(
            self.manage, "_resolve_password_by_target", return_value="pw"
        ):
            response = self.client.post(
                "/api/sdk/manage/discover", json={"target": "hcq@10.0.0.9"}
            )
        self.assertEqual(response.status_code, 404)

    def test_probe_via_manual_target(self):
        with mock.patch.object(
            self.manage, "_run_remote_probe",
            return_value=("DIR_OK\nREPO_OK\nSUB_GIT_OK\n", 0),
        ), mock.patch.object(
            self.manage, "_resolve_password_by_target", return_value="pw"
        ) as resolve:
            response = self.client.post(
                "/api/sdk/manage/probe",
                json={"provider": "ssh_git", "target": "hcq@10.0.0.9",
                      "repo_root": "/home/hcq/6_A16"},
            )
        self.assertEqual(response.status_code, 200, response.text)
        probe = response.json()["data"]["probe"]
        self.assertTrue(probe["has_sub_git_repo"])
        resolve.assert_called_once_with("10.0.0.9", "hcq", 22, "")

    def test_register_via_manual_target(self):
        with mock.patch.object(
            self.manage, "_run_remote_probe",
            return_value=("DIR_OK\nREPO_OK\nSUB_GIT_OK\n", 0),
        ), mock.patch.object(
            self.manage, "_resolve_password_by_target", return_value="env-pw"
        ), mock.patch.object(self.manage, "reload_source_runtime") as reload:
            reload.return_value = "AVAILABLE"
            response = self.client.post(
                "/api/sdk/manage/sources",
                json={"provider": "ssh_git", "target": "hcq@10.0.0.9",
                      "repo_root": "/home/hcq/6_Android16_0623"},
            )
        self.assertEqual(response.status_code, 200, response.text)
        source = response.json()["data"]["source"]
        self.assertEqual(source["ssh_host"], "10.0.0.9")
        self.assertEqual(source["ssh_username"], "hcq")
        self.assertEqual(source["source_id"], "6_Android16_0623")
        # env 解析出的口令被加密存储
        self.assertEqual(
            self.store.get_password("6_Android16_0623"), "env-pw"
        )


class ManageListLiveTests(_ManageApiHarness):
    def test_local_git_list_verifies_locally(self):
        """local_git 源在 list 刷新时本地探测，不 SSH。"""
        repo = self._make_temp_git_repo("local-fb")
        self.store.add(
            source_id="local-fb",
            provider="local_git",
            repo_root=str(repo),
            default_revision="main",
        )
        with mock.patch.object(self.manage, "_run_remote_probe") as remote:
            response = self.client.get("/api/sdk/manage/sources?verify=sync")
        self.assertEqual(response.status_code, 200)
        remote.assert_not_called()  # 本机路径绝不发起 SSH
        sources = response.json()["data"]["sources"]
        self.assertTrue(sources[0]["live"]["verified"])
        self.assertTrue(self.store.get("local-fb")["last_verified_ok"])

    def test_sync_verify_does_not_mark_re_registered_source(self):
        """A synchronous verify result must not update a replaced SDK source."""
        root = self._make_temp_git_repo("before-replace")
        self.store.add(source_id="same-id", provider="local_git", repo_root=str(root))
        replacement = self._make_temp_git_repo("after-replace")
        original_probe = self.manage._probe_local_path

        def replace_while_verifying(path):
            self.store.delete("same-id")
            self.store.add(
                source_id="same-id", provider="local_git", repo_root=str(replacement),
            )
            return original_probe(path)

        with mock.patch.object(self.manage, "_probe_local_path", side_effect=replace_while_verifying):
            response = self.client.get("/api/sdk/manage/sources?verify=sync")
        self.assertEqual(response.status_code, 200, response.text)
        current = self.store.get("same-id")
        self.assertEqual(current["repo_root"], str(replacement))
        self.assertNotIn("last_verified_at", current)
        self.assertNotIn("last_verified_ok", current)

    def test_local_git_missing_path_marked(self):

        missing_root = str(Path(self.directory.name) / "gone-repo")
        self.store.add(
            source_id="local-gone",
            provider="local_git",
            repo_root=missing_root,
        )
        response = self.client.get("/api/sdk/manage/sources?verify=sync")
        sources = response.json()["data"]["sources"]
        self.assertFalse(sources[0]["live"]["verified"])
        self.assertIn("不存在", sources[0]["live"]["reason"])
        self.assertFalse(self.store.get("local-gone")["last_verified_ok"])

    def test_register_local_git_source(self):
        repo = self._make_temp_git_repo("registered")
        with mock.patch.object(self.manage, "reload_source_runtime") as reload:
            reload.return_value = "AVAILABLE"
            response = self.client.post(
                "/api/sdk/manage/sources",
                json={
                    "provider": "local_git",
                    "repo_root": str(repo),
                    "default_revision": "main",
                },
            )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()["data"]["source"]
        self.assertEqual(payload["provider"], "local_git")
        self.assertEqual(payload["default_revision"], "main")
        self.assertEqual(payload["registry_state"], "AVAILABLE")
        reload.assert_called_once()

    def test_list_sources_runs_live_verification(self):
        self.store.add(
            source_id="a16",
            repo_root="/home/hcj/6_A16",
            ssh_host="10.10.10.206",
            ssh_port=22,
            ssh_username="hcj",
            ssh_password="p",
        )
        from features import system as ssh_module

        result_ok = mock.Mock(stdout="", stderr="", code=0, timed_out=False)
        instance = mock.MagicMock()
        instance.create_connection.return_value = mock.MagicMock()
        instance.execute_command.return_value = result_ok
        with mock.patch.object(ssh_module, "SSHManager", return_value=instance):
            response = self.client.get("/api/sdk/manage/sources?verify=sync")
        self.assertEqual(response.status_code, 200)
        sources = response.json()["data"]["sources"]
        self.assertEqual(len(sources), 1)
        self.assertTrue(sources[0]["live"]["verified"])
        # 校验状态已落盘
        record = self.store.get("a16")
        self.assertTrue(record["last_verified_ok"])
        # 加密口令不外泄
        self.assertNotIn("ssh_password_enc", sources[0])

    def test_list_sources_marks_missing_path(self):
        self.store.add(
            source_id="a16",
            repo_root="/home/hcj/gone",
            ssh_host="10.10.10.206",
            ssh_port=22,
            ssh_username="hcj",
            ssh_password="p",
        )
        from features import system as ssh_module

        result_fail = mock.Mock(stdout="", stderr="", code=1, timed_out=False)
        instance = mock.MagicMock()
        instance.create_connection.return_value = mock.MagicMock()
        instance.execute_command.return_value = result_fail
        with mock.patch.object(ssh_module, "SSHManager", return_value=instance):
            response = self.client.get("/api/sdk/manage/sources?verify=sync")
        sources = response.json()["data"]["sources"]
        self.assertFalse(sources[0]["live"]["verified"])
        self.assertFalse(self.store.get("a16")["last_verified_ok"])

    def test_auto_mode_returns_cached_and_defers_background_verify(self):
        """auto 模式：新鲜缓存直接返回；过期源转后台校验，响应不等待。

        多台编译服务器失联时同步校验会卡住列表——
        auto 模式必须立即返回（stale 源带缓存结果 + verify_state），
        校验完成后 last_verified_* 落盘，下次刷新可见。
        """
        import json as json_mod
        import time as time_mod
        from datetime import datetime, timedelta, timezone

        from features.sdk import source_manage_api as manage

        ok_at = (datetime.now(timezone.utc) - timedelta(seconds=10)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        stale_at = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        self.store.add(
            source_id="fresh-src", repo_root="/home/hcj/6_A16",
            ssh_host="10.10.10.206", ssh_port=22, ssh_username="hcj",
            ssh_password="p",
        )
        self.store.add(
            source_id="stale-src", repo_root="/home/hcj/7_A17",
            ssh_host="10.10.10.207", ssh_port=22, ssh_username="hcj",
            ssh_password="p",
        )
        # 直接写存储时间戳：fresh 源窗口内（last_verified_ok=True），
        # stale 源 2h 前（last_verified_ok=False → 缓存不可用但已过期）。
        payload = json_mod.loads(self.store.path.read_text(encoding="utf-8"))
        payload["sources"]["fresh-src"]["last_verified_at"] = ok_at
        payload["sources"]["fresh-src"]["last_verified_ok"] = True
        payload["sources"]["stale-src"]["last_verified_at"] = stale_at
        payload["sources"]["stale-src"]["last_verified_ok"] = False
        self.store.path.write_text(
            json_mod.dumps(payload), encoding="utf-8")
        self.addCleanup(manage._VERIFY_IN_FLIGHT.clear)
        # 后台校验路径打桩：确定性地返回"路径不存在"，等待线程收尾后
        # 断言落盘。绝不真连 SSH。
        with mock.patch.object(
            manage, "_probe_via_server",
            return_value={"verified": False, "reason": "路径不存在"},
        ) as probe:
            response = self.client.get("/api/sdk/manage/sources")
        # 响应立即返回，带 verify_state 与缓存结果。
        sources = {s["source_id"]: s for s in response.json()["data"]["sources"]}
        self.assertEqual(sources["fresh-src"]["verify_state"], "fresh")
        self.assertTrue(sources["fresh-src"]["live"]["verified"])
        self.assertEqual(sources["stale-src"]["verify_state"], "stale")
        self.assertIsNone(sources["stale-src"]["live"])  # 后台校验中
        # 等待后台线程收尾（打桩立即返回，秒级完成）。
        deadline = time_mod.time() + 5
        while manage._VERIFY_IN_FLIGHT and time_mod.time() < deadline:
            time_mod.sleep(0.05)
        self.assertFalse(manage._VERIFY_IN_FLIGHT)
        # stale 源确实在后台校验过（一次，不重复），结果已落盘。
        self.assertEqual(probe.call_count, 1)
        self.assertFalse(self.store.get("stale-src")["last_verified_ok"])
        self.assertIsNotNone(self.store.get("stale-src")["last_verified_at"])
        # fresh 源不重复校验。
        probed_roots = [call.args[1] for call in probe.call_args_list]
        self.assertNotIn("/home/hcj/6_A16", probed_roots)


class BatchRegisterTests(_ManageApiHarness):
    """POST /api/sdk/manage/sources/batch（弹框多选批量添加）。"""

    def test_batch_register_requires_paths(self):
        response = self.client.post("/api/sdk/manage/sources/batch", json={})
        self.assertEqual(response.status_code, 400)

    def test_batch_register_rejects_duplicate_paths(self):
        response = self.client.post(
            "/api/sdk/manage/sources/batch",
            json={"provider": "ssh_git", "target": "hcq@10.0.0.9",
                  "repo_roots": ["/home/hcj/6_A16", "/home/hcj/6_A16"]},
        )
        self.assertEqual(response.status_code, 422)

    def test_batch_register_rejects_oversized_batch(self):
        roots = [f"/home/hcj/sdk_{i:02d}" for i in range(17)]
        response = self.client.post(
            "/api/sdk/manage/sources/batch",
            json={"provider": "ssh_git", "target": "hcq@10.0.0.9",
                  "repo_roots": roots},
        )
        self.assertEqual(response.status_code, 422)

    def test_batch_register_via_single_ssh_connection(self):
        """一次 SSH 连接探测全部路径（206 认证 60s+ 只付一次成本）。"""
        from features import system as ssh_module

        result = mock.Mock(
            stdout="BPR|0|DIR REPO\nBPR|1|DIR GIT\n",
            stderr="", code=0, timed_out=False,
        )
        instance = mock.MagicMock()
        instance.create_connection.return_value = mock.MagicMock()
        instance.execute_command.return_value = result
        with mock.patch.object(
            ssh_module, "SSHManager", return_value=instance
        ) as ssh_cls, mock.patch.object(self.manage, "reload_source_runtime") as reload:
            reload.return_value = "AVAILABLE"
            response = self.client.post(
                "/api/sdk/manage/sources/batch",
                json={"provider": "ssh_git", "target": "hcq@10.0.0.9",
                      "repo_roots": ["/home/hcj/6_A16", "/home/hcj/7_A17"]},
            )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()["data"]
        self.assertEqual(data["failed"], [])
        self.assertEqual(
            [item["source_id"] for item in data["created"]],
            ["6_A16", "7_A17"],  # 目录名生成，大小写保留
        )
        # 只建立一次连接、执行一条命令（N 条路径不放大认证成本）。
        self.assertEqual(ssh_cls.call_count, 1)
        self.assertEqual(instance.execute_command.call_count, 1)
        reload.assert_called_once()

    def test_batch_register_partial_failure_keeps_rest(self):
        """单条路径非 SDK 树（无 git 证据）→ failed，不阻断其余条目。"""
        from features import system as ssh_module

        result = mock.Mock(
            stdout="BPR|0|DIR REPO\nBPR|1|DIR\n",  # 第 2 条：只有空目录
            stderr="", code=0, timed_out=False,
        )
        instance = mock.MagicMock()
        instance.create_connection.return_value = mock.MagicMock()
        instance.execute_command.return_value = result
        with mock.patch.object(
            ssh_module, "SSHManager", return_value=instance
        ), mock.patch.object(self.manage, "reload_source_runtime") as reload:
            reload.return_value = "AVAILABLE"
            response = self.client.post(
                "/api/sdk/manage/sources/batch",
                json={"provider": "ssh_git", "target": "hcq@10.0.0.9",
                      "repo_roots": ["/home/hcj/6_A16", "/home/hcj/not-sdk"]},
            )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()["data"]
        self.assertEqual([item["source_id"] for item in data["created"]], ["6_A16"])
        self.assertEqual(len(data["failed"]), 1)
        self.assertEqual(data["failed"][0]["repo_root"], "/home/hcj/not-sdk")
        self.assertIn("Android 源码树", data["failed"][0]["error"])

    def test_batch_register_local_git_sources(self):
        """local_git 批量：本地探测（绝不 SSH），缺失路径进 failed。"""
        repo = self._make_temp_git_repo("batch-local")
        missing = str(self.root / "gone-batch")
        with mock.patch.object(self.manage, "_run_remote_probe") as remote, \
                mock.patch.object(self.manage, "reload_source_runtime") as reload:
            reload.return_value = "AVAILABLE"
            response = self.client.post(
                "/api/sdk/manage/sources/batch",
                json={"provider": "local_git",
                      "repo_roots": [str(repo), missing]},
            )
        self.assertEqual(response.status_code, 200, response.text)
        remote.assert_not_called()
        data = response.json()["data"]
        self.assertEqual(len(data["created"]), 1)
        self.assertTrue(data["created"][0]["source_id"].startswith("batch-local"))
        self.assertEqual(len(data["failed"]), 1)
        self.assertIn("不存在", data["failed"][0]["error"])

    def test_batch_persisted_records_survive_reload_failure(self):
        first = self._make_temp_git_repo("partial-a")
        second = self._make_temp_git_repo("partial-b")
        with mock.patch.object(self.manage, "reload_source_runtime",
                               side_effect=RuntimeError("reload unavailable")) as reload:
            response = self.client.post(
                "/api/sdk/manage/sources/batch",
                json={"provider": "local_git", "repo_roots": [str(first), str(second)]},
            )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()["data"]
        self.assertFalse(data["runtime_reload_ok"])
        self.assertEqual(len(data["created"]), 2)
        self.assertTrue(all(row["registry_state"] == "RELOAD_FAILED"
                            for row in data["created"]))
        self.assertEqual(len(self.store.list_sources()), 2)
        self.assertEqual(reload.call_count, 2)

    def test_batch_all_invalid_does_not_reload(self):
        with mock.patch.object(self.manage, "reload_source_runtime") as reload:
            response = self.client.post(
                "/api/sdk/manage/sources/batch",
                json={"provider": "local_git",
                      "repo_roots": [str(self.root / "does-not-exist")]},
            )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()["data"]
        self.assertEqual(data["created"], [])
        self.assertEqual(len(data["failed"]), 1)
        self.assertTrue(data["runtime_reload_ok"])
        reload.assert_not_called()

    def test_batch_probe_command_and_parser(self):
        """BPR 标记协议：路径含空格安全，多标记同行不丢行，缺行可由数量校验兜底。"""
        import subprocess

        existing = self.root / "real-sdk"
        (existing / ".repo").mkdir(parents=True)
        (existing / ".repo" / "manifest.xml").write_text("<manifest/>", encoding="utf-8")
        (existing / "build").mkdir()
        (existing / "build" / "envsetup.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        spaced = self.root / "my sdk"
        command = self.manage._batch_probe_command(
            [str(spaced), str(existing)]
        )
        stdout = subprocess.run(
            ["bash", "-c", command],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout
        probes = self.manage._parse_batch_probe(stdout)
        self.assertEqual(len(probes), 2)
        self.assertFalse(probes[0]["path_exists"])  # 不存在（含空格路径不炸）
        self.assertTrue(probes[1]["path_exists"])   # 存在
        self.assertTrue(probes[1]["is_repo_workspace"])  # 多标记同行不丢失
        self.assertTrue(probes[1]["is_android_tree"])
        # 缺行 → 数量不符 → _batch_probe_via_target 报 502（解析端兜底）。
        self.assertEqual(len(self.manage._parse_batch_probe("BPR|0|DIR REPO\n")), 1)

    def test_probe_supports_multiple_repo_roots(self):
        """POST /probe 传入 repo_roots 时批量探测全部选中路径并返回 probes 列表。"""
        from features import system as ssh_module

        result = mock.Mock(
            stdout="BPR|0|DIR REPO ANDROID \nBPR|1|DIR \n",
            stderr="", code=0, timed_out=False,
        )
        instance = mock.MagicMock()
        instance.create_connection.return_value = mock.MagicMock()
        instance.execute_command.return_value = result
        with mock.patch.object(ssh_module, "SSHManager", return_value=instance):
            response = self.client.post(
                "/api/sdk/manage/probe",
                json={
                    "provider": "ssh_git",
                    "target": "hcq@10.10.10.206",
                    "repo_roots": ["/home/hcq/4_Android14_0302", "/home/hcq/empty"],
                },
            )
        self.assertEqual(response.status_code, 200, response.text)
        probes = response.json()["data"]["probes"]
        self.assertEqual(len(probes), 2)
        self.assertTrue(probes[0]["is_repo_workspace"])
        self.assertEqual(probes[0]["repo_root"], "/home/hcq/4_Android14_0302")
        self.assertEqual(probes[0]["android_version"], "Android14")
        self.assertFalse(probes[1]["is_repo_workspace"])
        self.assertEqual(instance.execute_command.call_count, 1)

    def test_discover_marks_already_configured_candidates(self):
        """已配置的远端/本机 SDK 路径在 discover 结果中标记 already_configured。"""
        self.store.add(
            source_id="7_Android17_1225",
            repo_root="/home/hcq/7_Android17_1225",
            ssh_host="10.10.10.206",
            ssh_username="hcq",
            ssh_port=22,
        )
        # 不同主机的同名路径不应误标。
        self.store.add(
            source_id="other-host-a16",
            repo_root="/home/hcq/7_Android16_rkr2",
            ssh_host="10.10.10.207",
            ssh_username="hcq",
            ssh_port=22,
        )
        fake_candidates = [
            {"path": "/home/hcq/7_Android17_1225", "kind": "REPO", "kind_label": "repo 工作区"},
            {"path": "/home/hcq/7_Android16_rkr2", "kind": "REPO", "kind_label": "repo 工作区"},
        ]
        with mock.patch.object(
            self.manage, "_discover_via_target", return_value=fake_candidates,
        ):
            response = self.client.post(
                "/api/sdk/manage/discover",
                json={"target": "hcq@10.10.10.206"},
            )
        self.assertEqual(response.status_code, 200, response.text)
        items = response.json()["data"]["candidates"]
        self.assertEqual(len(items), 2)
        self.assertTrue(items[0].get("already_configured"))
        self.assertEqual(items[0].get("source_id"), "7_Android17_1225")
        self.assertFalse(items[1].get("already_configured", False))


if __name__ == "__main__":
    unittest.main()
