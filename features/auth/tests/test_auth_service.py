import sqlite3
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from features.auth.service import DEFAULT_SESSION_ABSOLUTE_HOURS, AuthService


class AuthServiceConcurrencyTests(unittest.TestCase):
    def test_default_absolute_session_lifetime_is_bounded(self):
        self.assertEqual(DEFAULT_SESSION_ABSOLUTE_HOURS, 24)

    def test_demoted_admin_cannot_write_a_grant_using_stale_identity(self):
        with TemporaryDirectory() as tmp:
            service = AuthService(Path(tmp) / 'auth.sqlite3')
            service.create_initial_admin('admin', 'strongpass1')
            authorizer = service.create_user('other-admin', 'strongpass2', role='admin')
            ordinary = service.create_user('ordinary', 'strongpass3', role='user')
            token = service.create_session(ordinary.id)

            self.assertTrue(service.elevate_session(token, authorizer))
            service.update_user(authorizer.id, role='user')
            self.assertFalse(service.elevate_session(token, authorizer))
            service.update_user(authorizer.id, role='admin')
            self.assertIsNone(service.get_elevation_grant(token))

    def test_preexisting_long_lived_session_obeys_current_absolute_limit(self):
        with TemporaryDirectory() as tmp:
            service = AuthService(Path(tmp) / 'auth.sqlite3')
            user = service.create_initial_admin('admin', 'strongpass1')
            token = service.create_session(user.id)
            now = datetime.now(timezone.utc)
            with service._connect() as conn:
                conn.execute('UPDATE platform_sessions SET created_at=?, expires_at=?, idle_expires_at=?', (
                    (now - timedelta(days=2)).isoformat(),
                    (now + timedelta(days=36500)).isoformat(),
                    (now + timedelta(hours=12)).isoformat(),
                ))
            self.assertIsNone(service.get_user_for_token(token))

    def test_only_one_initial_admin_can_be_created_across_instances(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'auth.sqlite3'
            services = [AuthService(db_path), AuthService(db_path)]
            barrier = threading.Barrier(2)
            outcomes = []

            def create(index):
                barrier.wait()
                try:
                    services[index].create_initial_admin(
                        f'admin{index}',
                        'strongpass1',
                    )
                    outcomes.append('created')
                except ValueError:
                    outcomes.append('rejected')

            threads = [threading.Thread(target=create, args=(index,)) for index in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            self.assertEqual(sorted(outcomes), ['created', 'rejected'])
            self.assertEqual(len(services[0].list_users()), 1)

    def test_concurrent_last_admin_demotions_never_leave_zero_admins(self):
        """两个独立 AuthService 实例（独立 SQLite 连接，模拟多 Uvicorn
        worker）同时降级仅剩的两位管理员：数据库事务必须保证至少一位
        存活。线程锁只保护单进程，若依赖它则两个 demotion 都会通过
        admin count=2 检查并留下 0 位管理员。"""
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'auth.sqlite3'
            services = [AuthService(db_path), AuthService(db_path)]
            admins = [
                services[0].create_initial_admin('admin1', 'strongpass1'),
                services[0].create_user('admin2', 'strongpass1', role='admin'),
            ]
            self.assertEqual(
                sorted(str(user['username']) for user in services[0].list_users()),
                ['admin1', 'admin2'],
            )
            self.assertEqual({user['id'] for user in services[0].list_users()},
                             {admin.id for admin in admins})
            barrier = threading.Barrier(2)
            outcomes = []

            def demote(index):
                barrier.wait()
                try:
                    services[index].update_user(admins[index].id, role='user')
                    outcomes.append('demoted')
                except ValueError:
                    outcomes.append('rejected')

            threads = [threading.Thread(target=demote, args=(index,)) for index in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            self.assertEqual(sorted(outcomes), ['demoted', 'rejected'])
            with sqlite3.connect(db_path) as conn:
                active_admins = conn.execute(
                    "SELECT COUNT(*) FROM platform_users"
                    " WHERE role='admin' AND disabled=0"
                ).fetchone()[0]
            self.assertGreaterEqual(active_admins, 1)

    def test_new_session_purges_revoked_sessions(self):
        with TemporaryDirectory() as tmp:
            service = AuthService(Path(tmp) / 'auth.sqlite3')
            user = service.create_initial_admin('admin', 'strongpass1')
            revoked = service.create_session(user.id)
            service.revoke_session(revoked)

            service.create_session(user.id)

            with sqlite3.connect(service.db_path) as conn:
                count = conn.execute(
                    'SELECT COUNT(*) FROM platform_sessions'
                ).fetchone()[0]
            self.assertEqual(count, 1)


if __name__ == '__main__':
    unittest.main()
