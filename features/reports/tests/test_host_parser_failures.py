import unittest

from features.reports.host_parser import HostLogParser


def _ts_line(body: str) -> str:
    """A normal tradefed host_log line with a timestamp + level/tag prefix."""
    return f"07-02 09:20:17 I/ModuleListener: {body}"


class HostLogFailureExtractionTests(unittest.TestCase):
    """Regression coverage for failure-body extraction in host_log parsing.

    The parser must collect the *full* multi-line failure body, including blank
    lines that separate paragraphs of the failure message, and stop only at the
    next timestamped log line (the real boundary between log entries).
    """

    def test_tradefed_host_log_file_extensions(self):
        for filename in (
            "host_log_112233.txt", "host_log_112233.log",
            "invoc_complete_host_log_4455.log", "end_host_log_345.txt",
            "host_log",
        ):
            with self.subTest(filename=filename):
                self.assertTrue(HostLogParser._is_host_log_filename(filename))
        self.assertFalse(HostLogParser._is_host_log_filename("device_logcat_test.txt"))
        self.assertFalse(HostLogParser._is_host_log_filename("host_log_1122.zip"))

    def test_multiline_failure_with_blank_lines_is_kept_intact(self):
        # 模拟被空行分段的 SELinux 失败内容。
        log = "\n".join([
            _ts_line("[1/1] RK3576GMS1 SuspendSepolicyTests#SuspendSepolicyTests FAILURE: "),
            "Unlabeled wakeup nodes found, your device is likely missing",
            "device/oem specific selinux genfscon rules for suspend.",
            "",
            "Please review and add the following generated rules to the",
            "device specific genfs_contexts:",
            "",
            "genfscon sysfs devices/platform/2ac90000.i2c/i2c-6/6-004e/power_supply/tcpm-source-psy-6-004e/wakeup7 u:object_r:sysfs_wakeup:s0",
            "",
            "Missing sysfs_wakeup labels",
            "",
            "Exit Code: 1",
            "07-02 09:20:17 D/BackgroundDeviceAction: next unrelated log entry",
        ])
        report = HostLogParser().parse_content(log, "android-vts-17_r1/android-vts")
        self.assertEqual(len(report.failures), 1)
        failure = report.failures[0]
        self.assertIn("SuspendSepolicyTests", failure.name)
        # The full body survived — including the parts after the blank lines.
        self.assertIn("genfscon sysfs devices/platform", failure.reason)
        self.assertIn("device specific genfs_contexts:", failure.reason)
        self.assertIn("Missing sysfs_wakeup labels", failure.reason)
        self.assertIn("Exit Code: 1", failure.reason)
        self.assertTrue(failure.raw_log.startswith(
            "07-02 09:20:17 I/ModuleListener: [1/1] RK3576GMS1"
        ))
        self.assertIn("genfscon sysfs devices/platform", failure.raw_log)
        # And nothing from the following unrelated log line leaked in.
        self.assertNotIn("BackgroundDeviceAction", failure.reason)

    def test_short_failure_does_not_consume_next_entry(self):
        # 单行失败不得吞掉下一条带时间戳的日志。
        log = "\n".join([
            _ts_line("[1/1] dev SomeModule#someTest FAILURE: short error"),
            "07-02 09:20:18 I/ConsoleReporter: SomeModule completed in 1s. 0 passed, 1 failed",
        ])
        report = HostLogParser().parse_content(log, "android-vts")
        self.assertEqual(len(report.failures), 1)
        self.assertIn("short error", report.failures[0].reason)
        self.assertNotIn("completed in", report.failures[0].reason)

    def test_two_consecutive_failures_are_split_correctly(self):
        # Two failures in a row, each with its own body, separated only by the
        # next FAILURE line. Neither should swallow the other.
        log = "\n".join([
            _ts_line("[1/2] dev Mod#t1 FAILURE: first error detail"),
            "  extra line for first",
            _ts_line("[2/2] dev Mod#t2 FAILURE: second error detail"),
            "  extra line for second",
            "07-02 09:20:20 D/Done: finished",
        ])
        report = HostLogParser().parse_content(log, "android-vts")
        self.assertEqual(len(report.failures), 2)
        self.assertIn("first error detail", report.failures[0].reason)
        self.assertIn("second error detail", report.failures[1].reason)
        # First failure did not bleed into the second.
        self.assertNotIn("second error", report.failures[0].reason)

    def test_extract_test_type_respects_word_boundaries_and_recognizes_sts(self):
        parser = HostLogParser()
        ambiguous_log = "07-02 09:20:17 I/Runner: checked objects and effects across projects\n"
        report = parser.parse_content(ambiguous_log, "run_20261222")
        self.assertEqual(report.test_type, "UNKNOWN")

        sts_log = "07-02 09:20:17 I/Runner: starting android-sts invocation on checked objects\n"
        sts_report = parser.parse_content(sts_log, "run_20261222")
        self.assertEqual(sts_report.test_type, "STS")

    def test_merge_report_test_type_preserves_gts_variants_without_blocking_cross_suite(self):
        from foundation.tradefed_report_type import merge_report_test_type

        self.assertEqual(merge_report_test_type("GTS-ROOT", "GTS"), "GTS-ROOT")
        self.assertEqual(merge_report_test_type("GTS-INTERACTIVE", "GTS"), "GTS-INTERACTIVE")
        self.assertEqual(merge_report_test_type("APTS", "GTS"), "APTS")
        self.assertEqual(merge_report_test_type("CTS", "GTS"), "GTS")
        self.assertEqual(merge_report_test_type("CTS-ON-GSI", "CTS"), "CTS-ON-GSI")


if __name__ == "__main__":
    unittest.main()
