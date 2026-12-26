"""Run the real wake-screen shell command against recorded dumpsys output.

Android 12+ no longer prints "Display Power: state=ON" or "mScreenState=ON"
in ``dumpsys power``; only ``mWakefulness`` reflects the display there.
"""

from __future__ import annotations

import subprocess
import unittest

from foundation.devices.action_spec import WAKE_SCREEN_SHELL_COMMAND, wake_screen_result


# Captured from a Rockchip rk3588 Android 17 device after KEYCODE_WAKEUP.
ANDROID_17_POWER_AWAKE = """Power Manager State:
  mWakefulness=Awake
  mWakefulnessChanging=false
Display Power: com.android.server.power.PowerManagerService$1@d066395
Power Groups:
  display:0
    mWakefulness=Awake
"""
ANDROID_17_POWER_DOZING = ANDROID_17_POWER_AWAKE.replace("mWakefulness=Awake", "mWakefulness=Dozing")
LEGACY_POWER_ON = "Display Power: state=ON\n"
POLICY_UNLOCKED = "WINDOW MANAGER POLICY state:\n      showing=false\n"
POLICY_LOCKED = "WINDOW MANAGER POLICY state:\n      showing=true\n"


def run_command(power: str, policy: str) -> tuple[int, str]:
    """Execute the device shell command locally with stubbed Android tools."""
    stub = (
        "dumpsys() { case \"$1\" in power) cat <<'EOF'\n" + power + "\nEOF\n;;"
        "window) cat <<'EOF'\n" + policy + "\nEOF\n;; esac; }\n"
        "input() { return 0; }\n"
        "sleep() { return 0; }\n"
        "wm() { return 0; }\n"
    )
    completed = subprocess.run(["sh", "-c", stub + WAKE_SCREEN_SHELL_COMMAND],
                               capture_output=True, text=True, timeout=30)
    return completed.returncode, completed.stdout


class WakeScreenShellCommandTests(unittest.TestCase):
    def test_android_17_wakefulness_reports_screen_on_and_keyguard(self):
        code, output = run_command(ANDROID_17_POWER_AWAKE, POLICY_UNLOCKED)

        self.assertEqual(code, 0)
        self.assertEqual(wake_screen_result("rk3588", code == 0, output)["success"], True)
        self.assertEqual(wake_screen_result("rk3588", code == 0, output)["screen"], "on")

    def test_legacy_display_power_state_still_reports_screen_on(self):
        code, output = run_command(LEGACY_POWER_ON, POLICY_UNLOCKED)

        self.assertEqual(code, 0)
        self.assertIn("GMS_SCREEN=on", output.splitlines())
        self.assertIn("GMS_KEYGUARD=unlocked", output.splitlines())

    def test_dozing_device_is_not_reported_as_awake_and_skips_keyguard(self):
        code, output = run_command(ANDROID_17_POWER_DOZING, POLICY_UNLOCKED)

        self.assertEqual(code, 1)
        self.assertEqual(wake_screen_result("rk3588", False, output)["screen"], "unknown")
        self.assertNotIn("GMS_KEYGUARD", output)

    def test_locked_keyguard_is_reported_separately(self):
        code, output = run_command(ANDROID_17_POWER_AWAKE, POLICY_LOCKED)

        self.assertEqual(code, 0)
        self.assertIn("GMS_KEYGUARD=locked", output.splitlines())
        result = wake_screen_result("rk3588", code == 0, output)
        self.assertEqual((result["screen"], result["keyguard"], result["success"]),
                         ("on", "locked", False))


if __name__ == "__main__":
    unittest.main()
