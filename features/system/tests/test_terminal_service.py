import unittest
from itertools import count
from unittest.mock import patch

from features.system.host.terminal.service import LocalPtyChannel, create_local_terminal_channel


class LocalPtyChannelTests(unittest.TestCase):
    def test_local_terminal_uses_same_term_type_as_xterm_client(self):
        with (
            patch.dict("os.environ", {"GMS_TEST_PRIVATE_SETTING": "test-only-marker"}),
            patch("features.system.host.terminal.service.LocalPtyChannel") as channel_class,
        ):
            create_local_terminal_channel(["/bin/sh"])

        env = channel_class.call_args.kwargs["env"]
        self.assertEqual(env["TERM"], "xterm-256color")
        self.assertNotIn("GMS_TEST_PRIVATE_SETTING", env)

    def test_pty_eof_does_not_skip_close_and_reap(self):
        channel = object.__new__(LocalPtyChannel)
        channel.fd = 99
        channel.closed = False
        with (
            patch("os.read", side_effect=OSError),
            patch("os.close") as close,
            patch.object(channel, "_terminate_child") as terminate,
        ):
            self.assertEqual(channel.recv(4096), b"")
            channel.close()
        close.assert_called_once_with(99)
        terminate.assert_called_once_with()

    def test_close_reaps_child_during_grace_period(self):
        channel = object.__new__(LocalPtyChannel)
        channel.pid = 12345
        channel.fd = 99
        channel.closed = False
        channel._reaped = False

        wait_results = [(0, 0), (12345, 15)]

        def fake_waitpid(_pid, options):
            return wait_results.pop(0)

        with (
            patch("features.system.host.terminal.service.os.close"),
            patch("features.system.host.terminal.service.os.kill") as kill,
            patch("features.system.host.terminal.service.os.waitpid", side_effect=fake_waitpid) as waitpid,
            patch("features.system.host.terminal.service.time.sleep"),
        ):
            channel.close()

        self.assertTrue(channel.closed)
        self.assertTrue(channel._reaped)
        kill.assert_called()
        self.assertEqual(waitpid.call_args_list[-1].args, (12345, 1))

    def test_close_uses_blocking_reap_after_kill(self):
        channel = object.__new__(LocalPtyChannel)
        channel.pid = 12345
        channel.fd = 99
        channel.closed = False
        channel._reaped = False

        wait_results = [(0, 0), (0, 0), (0, 0), (12345, 9)]
        monotonic_results = count()

        def fake_waitpid(_pid, options):
            return wait_results.pop(0)

        with (
            patch("features.system.host.terminal.service.os.close"),
            patch("features.system.host.terminal.service.os.kill"),
            patch("features.system.host.terminal.service.os.waitpid", side_effect=fake_waitpid) as waitpid,
            patch("features.system.host.terminal.service.time.monotonic", side_effect=monotonic_results),
            patch("features.system.host.terminal.service.time.sleep"),
        ):
            channel.close()

        self.assertTrue(channel._reaped)
        self.assertEqual(waitpid.call_args_list[-1].args, (12345, 0))


if __name__ == "__main__":
    unittest.main()
