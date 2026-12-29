import asyncio
import unittest
from importlib import import_module
from unittest.mock import AsyncMock, Mock, patch

from starlette.requests import Request


class GerritDashboardStatsTests(unittest.TestCase):
    def test_created_date_detail_filter_matches_trend_buckets(self):
        filter_by_created = import_module(
            "features.gerrit.config"
        ).filter_gerrit_changes_by_created_date
        changes = [
            {
                "number": 101,
                "subject": "created in range but updated later",
                "status": "NEW",
                "created": "2026-06-12 10:00:00.000000000",
                "updated": "2026-06-20 10:00:00.000000000",
            },
            {
                "number": 102,
                "subject": "created before range but updated in range",
                "status": "NEW",
                "created": "2026-06-11 10:00:00.000000000",
                "updated": "2026-06-12 10:00:00.000000000",
            },
        ]

        items = filter_by_created(changes, "2026-06-12", "2026-06-13")

        self.assertEqual([item["number"] for item in items], ["101"])

    def test_department_stats_merge_members(self):
        summarize = import_module(
            "features.gerrit.config"
        ).summarize_gerrit_department_results
        data = summarize([
            {
                "owner": "a@example.com",
                "summary": {"total_count": 2, "merged_count": 1, "open_count": 1, "abandoned_count": 0, "pending_review_count": 1},
                "trends": {"daily": [{"date": "2026-06-01", "count": 2}], "weekly": [], "monthly": [], "yearly": []},
            },
            {
                "owner": "b@example.com",
                "summary": {"total_count": 3, "merged_count": 2, "open_count": 1, "abandoned_count": 0, "pending_review_count": 0},
                "trends": {"daily": [{"date": "2026-06-01", "count": 1}], "weekly": [], "monthly": [], "yearly": []},
            },
        ])

        self.assertEqual(data["summary"]["total_count"], 5)
        self.assertEqual(data["summary"]["pending_review_count"], 1)
        self.assertEqual(data["trends"]["daily"], [{"date": "2026-06-01", "count": 3}])

    def test_history_query_uses_real_statuses(self):
        api = import_module("features.gerrit.api")
        query = api._gerrit_history_query("a@example.com")
        self.assertIn("status:open", query)
        self.assertIn("status:merged", query)
        self.assertIn("status:abandoned", query)
        self.assertNotIn("status:any", query)

    def test_ssh_query_removes_status_any_and_pages_with_start_flag(self):
        service = import_module("features.gerrit.service")

        self.assertEqual(
            service._query_for_ssh("owner:a@example.com status:any limit:500", limit=200),
            "owner:a@example.com limit:200",
        )
        self.assertEqual(
            service._ssh_gerrit_query_args("owner:a@example.com limit:200", start=400),
            [
                "gerrit", "query", "--format=JSON", "--submit-records",
                "--start", "400", "--", "owner:a@example.com limit:200",
            ],
        )

    def test_effective_limits_support_unbounded_history(self):
        effective_limit = import_module(
            "features.gerrit.api"
        )._effective_history_limit

        self.assertIsNone(effective_limit(
            {"max_history_changes": 0, "query_limit": 500},
            {"max_history_changes": 0},
        ))
        self.assertEqual(effective_limit(
            {"max_history_changes": 300, "query_limit": 500},
            {},
        ), 300)

    def test_all_department_uses_all_department_owners(self):
        owners_for_profile = import_module(
            "features.gerrit.api"
        )._owners_for_department_profile
        cfg = {
            "department_profiles": [
                {"id": "all", "name": "全部部门", "owners": ["all@example.com"]},
                {"id": "sys-1", "name": "系统一部", "owners": ["a@example.com"]},
                {"id": "sys-2", "name": "系统二部", "owners": ["a@example.com", "b@example.com"]},
            ]
        }

        self.assertEqual(
            owners_for_profile(cfg, cfg["department_profiles"][0]),
            ["all@example.com", "a@example.com", "b@example.com"],
        )

    def test_connectivity_probe_never_interpolates_host_into_shell(self):
        api = import_module("features.gerrit.api")
        request = Request({
            "type": "http",
            "method": "GET",
            "path": "/api/gerrit/connectivity",
            "headers": [],
        })
        process = Mock(returncode=0)
        process.communicate = AsyncMock(return_value=(b"200", b""))
        writer = Mock()
        writer.wait_closed = AsyncMock()
        hostile_host = "gerrit.example"
        from foundation.net.outbound import ResolvedOutboundTarget
        target = ResolvedOutboundTarget("https://gerrit.example/", hostile_host, 443, ("93.184.216.34",))

        with patch.object(api, "resolve_gerrit_target", return_value=target), patch.object(
            api,
            "_dashboard_config_for_request",
            return_value={"ssh_host": hostile_host, "ssh_port": 29418},
        ), patch.object(
            api.asyncio,
            "create_subprocess_exec",
            new=AsyncMock(return_value=process),
        ) as create_process, patch.object(
            api.asyncio,
            "open_connection",
            new=AsyncMock(return_value=(Mock(), writer)),
        ) as open_connection:
            result = asyncio.run(api.check_gerrit_connectivity(request))

        commands = [call.args for call in create_process.call_args_list]
        self.assertEqual(commands[0][:7], (
            "ping", "-c", "2", "-W", "2", "--", "93.184.216.34"
        ))
        self.assertEqual(commands[1][0], "curl")
        self.assertEqual(commands[1][-1], f"https://{hostile_host}/")
        self.assertNotIn("bash", {command[0] for command in commands})
        open_connection.assert_awaited_once_with("93.184.216.34", 29418)
        self.assertNotIn("-sk", commands[1])
        self.assertIn("--resolve", commands[1])
        self.assertEqual(result["data"]["ping_raw"], "")
        self.assertTrue(result["data"]["ssh_port_ok"])


def test_commit_message_ssh_args_are_opt_in():
    from features.gerrit.service import _ssh_gerrit_query_args

    sha = 'a' * 40
    default = _ssh_gerrit_query_args('owner:a@example.com limit:200', start=400)
    assert default == [
        'gerrit', 'query', '--format=JSON', '--submit-records',
        '--start', '400', '--', 'owner:a@example.com limit:200',
    ]
    asked = _ssh_gerrit_query_args(
        f'(commit:{sha}) (status:merged OR status:open)', commit_message=True,
    )
    assert asked[:5] == ['gerrit', 'query', '--format=JSON', '--submit-records', '--current-patch-set']
    assert '--commit-message' in asked
    assert asked[-1].startswith('(commit:')


def test_ssh_transport_preserves_gerrit_query_quotes(monkeypatch):
    import shlex

    from features.gerrit import service

    cfg = {'base_url': 'https://gerrit.example', 'ssh_host': 'gerrit.example', 'ssh_user': 'bot'}
    query = '(subject:"[Fix] AppBinding callback" OR subject:"Don\'t drop listeners") status:merged'
    monkeypatch.setattr(service, '_gerrit_ssh_prefix', lambda _cfg: ['ssh', 'gerrit.example'])

    class Process:
        returncode = 0

        async def communicate(self):
            return b'{"type":"stats","rowCount":0}\\n', b''

    async def spawn(*cmd, **_kwargs):
        # OpenSSH joins remote argv; the Gerrit SSH parser consumes one
        # quoting layer before the actual change-query parser runs.
        assert shlex.split(' '.join(cmd[2:]))[-1] == query
        return Process()

    monkeypatch.setattr(service.asyncio, 'create_subprocess_exec', spawn)
    result = asyncio.run(service._query_gerrit_via_ssh_once(cfg, query, commit_message=True))
    assert not result['error']


if __name__ == "__main__":
    unittest.main()
