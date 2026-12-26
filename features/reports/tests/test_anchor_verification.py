"""Wiki→codesearch 串联溯源管线测试（ADR 0014 阶段 ②-④）。

verify_background_anchors 把 background 命中的 source_anchors 逐一送到
本地 codesearch 检查路径存在性；这里用桩替换 run_codesearch_process，
不真正起子进程。语义契约：路径命中只产生 path_matched 级别，
绝不产生 verified=True 之类过强语义。
"""

import unittest
from unittest.mock import patch

from features.reports import anchor_verification as av
from foundation.proc.command_result import CommandResult


def _hit(title: str, anchors: list[dict]) -> dict:
    return {"title": title, "source_anchors": anchors}


def _anchor(path: str = "services/core/java/com/android/server/am/OomAdjuster.java") -> dict:
    return {
        "repo": "platform/frameworks/base",
        "revision": "android-17.0.0_r1",
        "path": path,
        "evidence_type": "aosp",
    }


class _CodesearchStub:
    """按 keywords 返回命中的 codesearch 子进程桩。"""

    def __init__(self, known: set[str]):
        self.known = known
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str], cwd: str, *, timeout: float = 30.0):
        self.calls.append(cmd)
        keywords = cmd[cmd.index("--keywords") + 1]
        if keywords in self.known:
            return CommandResult(
                stdout=f"[path] frameworks/base/{keywords}\n  project: Android17\n"
            )
        return CommandResult(stdout="")


class AnchorVerificationTests(unittest.TestCase):
    def test_path_matched_anchor_reports_local_path(self):
        path = "services/core/java/com/android/server/am/OomAdjuster.java"
        stub = _CodesearchStub({path})
        with patch("features.sdk.source_codesearch.run_codesearch_process", stub), \
                patch.dict(av.__dict__, {"MAX_VERIFIED_ANCHORS": 4}):
            out = av.verify_background_anchors(
                [_hit("LMKD", [_anchor()])], android_version="17"
            )
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0]["path_present"])
        self.assertEqual(out[0]["evidence_level"], av.EVIDENCE_PATH_MATCHED)
        self.assertNotIn("verified", out[0])
        self.assertEqual(
            out[0]["verification"]["local_path"],
            f"frameworks/base/{path}",
        )
        self.assertEqual(out[0]["anchor"]["repo"], "platform/frameworks/base")
        command = stub.calls[0]
        self.assertEqual(command[command.index("--keywords") + 1], path)
        self.assertEqual(command[command.index("--project") + 1], "Android17")

    def test_path_missing_anchor_is_false_not_removed(self):
        stub = _CodesearchStub(set())
        with patch("features.sdk.source_codesearch.run_codesearch_process", stub):
            out = av.verify_background_anchors([_hit("LMKD", [_anchor()])])
        self.assertEqual(len(out), 1)
        self.assertFalse(out[0]["path_present"])
        self.assertEqual(out[0]["evidence_level"], av.EVIDENCE_PATH_MISSING)
        self.assertIsNone(out[0]["verification"])

    def test_url_only_anchor_is_skipped_without_search(self):
        stub = _CodesearchStub(set())
        anchor = {"repo": "", "path": "", "url": "https://example.com/x"}
        with patch("features.sdk.source_codesearch.run_codesearch_process", stub):
            out = av.verify_background_anchors([_hit("t", [anchor])])
        self.assertEqual(stub.calls, [])
        # url-only anchor 无从溯源：整体跳过，不产生条目。
        self.assertEqual(out, [])

    def test_budget_caps_codesearch_calls_and_dedups(self):
        stub = _CodesearchStub(set())
        hits = [
            _hit(f"h{i}", [_anchor(path=f"a/b/File{i}.java")]) for i in range(8)
        ] + [_hit("dup", [_anchor(path="a/b/File0.java")])]
        with patch("features.sdk.source_codesearch.run_codesearch_process", stub):
            out = av.verify_background_anchors(hits)
        self.assertEqual(len(stub.calls), av.MAX_VERIFIED_ANCHORS)
        # 预算内的 anchor 跑子进程（path_missing，无 reason）；超出预算的
        # anchor 显式产出 unknown + budget_exhausted（可与「codesearch
        # 不可用」区分）；重复 anchor 不重跑子进程，但已缓存结论仍要回挂
        # 到后续 hit，不能因全局去重丢失关联。
        self.assertEqual(len(out), 8 + 1)
        exhausted = [v for v in out if v.get("reason") == "budget_exhausted"]
        self.assertEqual(len(exhausted), 4)
        self.assertTrue(all(
            v["evidence_level"] == av.EVIDENCE_UNKNOWN for v in exhausted
        ))
        ran = [v for v in out if "reason" not in v]
        self.assertEqual(len(ran), av.MAX_VERIFIED_ANCHORS + 1)
        self.assertEqual(out[-1]["anchor"]["path"], "a/b/File0.java")
        self.assertNotIn("reason", out[-1])

    def test_bare_filename_anchor_is_skipped_without_budget(self):
        """裸文件名（无 /）无从做文件级溯源：跳过、不扣预算、不产条目。"""
        stub = _CodesearchStub(set())
        hits = [
            _hit("bare", [{"repo": "r", "path": "Utils.java"}]),
            _hit("real", [_anchor()]),
        ]
        with patch("features.sdk.source_codesearch.run_codesearch_process", stub):
            out = av.verify_background_anchors(hits)
        self.assertEqual(stub.calls, [_ for _ in stub.calls])  # stub 收到调用
        self.assertEqual(len(stub.calls), 1)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["hit_title"], "real")

    def test_crashing_verifier_degrades_to_unknown(self):
        def boom(cmd: list[str], cwd: str, *, timeout: float = 30.0):
            raise RuntimeError("codesearch down")

        with patch("features.sdk.source_codesearch.run_codesearch_process", boom):
            out = av.verify_background_anchors([_hit("t", [_anchor()])])
        self.assertEqual(len(out), 1)
        self.assertIsNone(out[0]["path_present"])
        self.assertEqual(out[0]["evidence_level"], av.EVIDENCE_UNKNOWN)

    def test_unavailable_codesearch_is_unknown(self):
        with patch("features.sdk.source_codesearch.run_codesearch_process", return_value=None):
            out = av.verify_background_anchors([_hit("t", [_anchor()])])
        self.assertIsNone(out[0]["path_present"])
        self.assertEqual(out[0]["evidence_level"], av.EVIDENCE_UNKNOWN)

    def test_same_basename_at_wrong_path_is_not_matched(self):
        result = CommandResult(
            stdout="[path] unrelated/module/OomAdjuster.java\n  project: Android17\n"
        )
        with patch("features.sdk.source_codesearch.run_codesearch_process", return_value=result):
            out = av.verify_background_anchors([_hit("t", [_anchor()])])
        self.assertFalse(out[0]["path_present"])
        self.assertEqual(out[0]["evidence_level"], av.EVIDENCE_PATH_MISSING)


    def test_shared_path_lookup_preserves_each_anchor_metadata(self):
        first = _anchor()
        second = {**first, "revision": "android-16.0.0_r1", "evidence_type": "other"}
        stub = _CodesearchStub({first["path"]})
        with patch("features.sdk.source_codesearch.run_codesearch_process", stub):
            out = av.verify_background_anchors([_hit("first", [first]), _hit("second", [second])])
        self.assertEqual(len(stub.calls), 1)
        self.assertEqual(out[0]["verification"]["revision"], first["revision"])
        self.assertEqual(out[1]["verification"]["revision"], second["revision"])
        self.assertEqual(out[1]["verification"]["evidence_type"], "other")
        self.assertIsNot(out[0]["verification"], out[1]["verification"])


if __name__ == "__main__":
    unittest.main()
