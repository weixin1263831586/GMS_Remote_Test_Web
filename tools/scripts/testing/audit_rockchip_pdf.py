"""Read-only regression against the exact uploaded 88-page technical guide.

Only aggregate counts and check names are emitted; no PDF or extracted text is
published as an artifact. The source is located by SHA-256, not a user name.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from foundation.documents.parser import parse_pdf
from foundation.documents.progress import document_progress
from foundation.storage.database import connect_readonly


SOURCE_SHA256 = "77a69c13be143ed9ae1fb2309273eb00ce3c699005c160e7d0ad69b3c6babd57"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() if hasattr(hashlib, "file_digest") else _digest(stream)


def _digest(stream):
    sha = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        sha.update(chunk)
    return sha.hexdigest()


def locate(db, attachments):
    with connect_readonly(db) as conn:
        rows = conn.execute("""
            SELECT d.user_id,d.doc_id,a.path
            FROM knowledge_docs d
            JOIN knowledge_attachments a ON a.attachment_id=d.original_attachment_id
                AND a.doc_id=d.doc_id AND a.user_id=d.user_id
            JOIN knowledge_nodes n ON n.node_id=d.node_id
            WHERE d.original_sha256=? AND n.archived=0
        """, (SOURCE_SHA256,)).fetchall()
    for row in rows:
        path = Path(row["path"]).resolve()
        root = (attachments / row["user_id"] / row["doc_id"]).resolve()
        if path.is_relative_to(root) and path.is_file() and digest(path) == SOURCE_SHA256:
            return path
    raise FileNotFoundError("Exact uploaded PDF not found; do not substitute a different revision")


def native_coverage(path, sections):
    import pypdfium2 as pdfium

    pattern = re.compile(r"\b[A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+\b")
    count = missing = 0
    affected = []
    pdf = pdfium.PdfDocument(str(path))
    try:
        for number in range(1, len(pdf) + 1):
            page = pdf[number - 1]
            try:
                textpage = page.get_textpage()
                try:
                    expected = set(pattern.findall(textpage.get_text_range()))
                finally:
                    textpage.close()
                present = set(pattern.findall(sections.get(number, "")))
                absent = expected - present
                count += len(expected)
                missing += len(absent)
                if absent:
                    affected.append(number)
            finally:
                page.close()
    finally:
        pdf.close()
    return {"native_identifiers": count, "missing_identifiers": missing,
            "affected_pages": affected}


def code_blocks(markdown, *, language=None):
    """Return fenced code contents without mistaking comments for headings."""
    blocks = []
    fence = None
    info = ""
    lines = []
    for line in markdown.splitlines():
        match = re.match(r"^ {0,3}(\x60{3,}|~{3,})(.*)$", line)
        if fence is None:
            if match:
                fence = match[1]
                info = match[2].strip().casefold()
                lines = []
        elif match and match[1][0] == fence[0] and len(match[1]) >= len(fence) and not match[2].strip():
            if language is None or info == language:
                blocks.append(lines)
            fence = None
        else:
            lines.append(line)
    return blocks


def contains_code_lines(markdown, expected, *, language=None):
    """Require the full consecutive logical lines inside a single code fence."""
    def normalize(line):
        return re.sub(r"\s+", " ", line).strip()
    expected = list(map(normalize, expected))
    for block in code_blocks(markdown, language=language):
        lines = list(map(normalize, block))
        if any(lines[i:i+len(expected)] == expected for i in range(len(lines)-len(expected)+1)):
            return True
    return False


def audit(path):
    if digest(path) != SOURCE_SHA256:
        raise ValueError("Source digest mismatch")
    events = []
    with document_progress(events.append):
        result = parse_pdf(path)
    pages = result.structure["pages"]
    sections = {p["page"]: result.markdown[p["start"]:p["end"]]
                for p in pages if p["status"] == "text"}
    coverage = native_coverage(path, sections)
    checks = {
        "native_identifier_coverage_complete": coverage["missing_identifiers"] == 0,
        "table_page_9": all(token in sections.get(9, "") for token in (
            "sub-license", "APE_API_KEY", "android-partner-api@company.com")),
        "table_page_39": all(token in sections.get(39, "") for token in (
            "android-partner-api@company.com", "/vendor/bin/rockchip_rkp_factory_extraction_tool")),
        "table_page_55": all(token in sections.get(55, "") for token in (
            "android-cts-xxx-arm_64.zip", "run retry --retry 0",
            "run cts-on-gsi-soc -m module_name -t case_name")),
        "heading_page_17_not_duplicated": sections.get(17, "").count("固件基础配置") == 1
            and "pdf-images/" not in sections.get(17, ""),
        "test_tree_page_39_not_duplicated": sections.get(39, "").count("GtsGmscoreHostTestCases") == 1
            and "pdf-images/" not in sections.get(39, ""),
        "original_bookmarks": len(result.structure.get("bookmarks", [])) == 119
            and {"title": "各测试套件说明", "level": 2, "page": 55} in result.structure["bookmarks"]
            and {"title": "CTS-ON-GSI-SOC", "level": 3, "page": 55} in result.structure["bookmarks"],
        "table_page_55_single_row": all(
            any(all(token in line for token in (
                archive, command, "run retry --retry 0",
                command + " -m module_name -t case_name"))
                for line in sections.get(55, "").splitlines() if line.lstrip().startswith("|"))
            for archive, command in (
                ("android-cts-xxx-linux_x86-arm.zip", "run cts"),
                ("android-cts-xxx-arm_64.zip", "run cts-on-gsi"),
                ("android-cts-xxx-arm_64.zip", "run cts-on-gsi-soc"),
            )),
        "media_command_continuations_page_60": bool(re.search(
            r"run cts -m CtsMediaTestCases[ \t]+\\\n[ \t]*--module-arg",
            sections.get(60, ""))) and bool(re.search(
            r"run gts[ \t]+\\\n[ \t]*--module-arg", sections.get(60, ""))),
        "grf_page_12_code_output": contains_code_lines(sections.get(12, ""), [
            "console:/ $ getprop | grep api_level",
            "[ro.board.first_api_level]: [34] # Vendor API Level (Android 14)",
            "[ro.llndk.api_level]: [202404]",
            "[ro.product.first_api_level]: [35] # Product API Level (Android 15)",
            "[ro.vendor.api_level]: [34] # 与 ro.board.first_api_level 一致",
        ]),
        "makefile_page_20_logical_assignment": contains_code_lines(sections.get(20, ""), [
            "+BOARD_SUPER_PARTITION_SIZE := 4294967296",
            "+BOARD_ROCKCHIP_DYNAMIC_PARTITIONS_SIZE := $(shell expr $(BOARD_SUPER_PARTITION_SIZE) - 4194304)",
        ]),
        "selinux_page_22_code_output": contains_code_lines(sections.get(22, ""), [
            "netd_integration_test",
            "NetdSELinuxTest#CheckProperMTULabels",
            "SuspendSepolicyTests",
            "SuspendSepolicyTests#SuspendSepolicyTests",
            "CtsSecurityHostTestCases",
            "android.security.cts.SELinuxHostTest#testNoBugreportDenials ## 需要打开宏",
            "BOARD_SELINUX_ENFORCING ?= true",
        ]),
        "camera_page_31_code_output": contains_code_lines(sections.get(31, ""), [
            "console:/ $ pm list features | grep camera",
            "feature:android.hardware.camera ## 后摄Camera",
            "feature:android.hardware.camera.any ## 必须(只要有Camera必须申明该feature)",
            "feature:android.hardware.camera.external ## Usb Camera",
            "feature:android.hardware.camera.front ## 前摄Camera",
        ]),
        "fstab_page_31_logical_record": contains_code_lines(sections.get(31, ""), [
            "/dev/block/by-name/userdata /data f2fs noatime,nosuid,nodev,discard,reserve_root=32768,resgid=1065",
        ]),
        "camera_page_31_diff_annotation": contains_code_lines(sections.get(31, ""), [
            "- const uint8_t facing = ANDROID_LENS_FACING_EXTERNAL;",
            "+ const uint8_t facing = ANDROID_LENS_FACING_FRONT; ## 后摄配置 ANDROID_LENS_FACING_BACK",
            "UPDATE(ANDROID_LENS_FACING, &facing, 1);",
        ], language="diff"),
        "camera_page_31_java_diff_language": any(
            any("VideoModule.java" in line and "git diff" in line for line in block)
            and any(line.startswith("-") for line in block)
            and any(line.startswith("+") for line in block)
            for block in code_blocks(sections.get(31, ""), language="diff")),
        "makefile_page_62_nested_expression": contains_code_lines(sections.get(62, ""), [
            "BOARD_ROCKCHIP_DYNAMIC_PARTITIONS_SIZE := $(shell expr $(BOARD_SUPER_PARTITION_SIZE) - 4194304)",
        ]),
        "code_comments_not_headings": not any(re.search(
            r"(?m)^#{1,6}\s+(?:Vendor API Level|Product API Level|与 ro\.board\.first_api_level|必须\(只要有Camera)", sections.get(page, ""))
            for page in (12, 31)),
        "all_88_pages": result.structure["page_count"] == 88 and len(sections) == 88,
        "real_page_progress": [event.get("completed") for event in events
                               if event["phase"] == "exporting"] == list(range(89)),
        "conversion_not_estimated": {"phase": "converting", "total": 88} in events,
        "heading_page_17": bool(re.search(r"(?m)^#{1,6} +固件基础配置\s*$", sections.get(17, ""))),
        "commands_page_17": bool(re.search(
            r"source build/envsetup\.sh\s*\n\s*lunch rk3588s_t-user\s*\n\s*source device/rockchip/common/scripts/check_gms_env\.sh",
            sections.get(17, ""))),
        "frp_page_20": "BUILD_WITH_GOOGLE_FRP := true" in sections.get(20, ""),
        "avb_page_20": "BOARD_AVB_ENABLE := true" in sections.get(20, ""),
        "selinux_page_21": "BOARD_SELINUX_ENFORCING ?= true" in sections.get(21, ""),
        "test_tree_page_39": all(token in sections.get(39, "") for token in (
            "GtsGmscoreHostTestCases",
            "com.google.android.gts.security.AttestationRootHostTest#testRsaAttestationChainRemProvLength",
            "com.google.android.gts.security.AttestationRootHostTest#testEcAttestationChainRemProvLengthTee")),
        "vts_page_80": all(token in sections.get(80, "") for token in (
            "vts_libsnapshot_test", "vts_ota_config_test", "vts_virtual_ab_test",
            "vts_treble_vintf_vendor_test")),
        "makefile_page_81": "PRODUCT_PACKAGES" in sections.get(81, ""),
    }
    print(json.dumps({"checks": checks, "pages": len(sections),
                      "coverage": coverage,
                      "parser": result.structure["parser_revision"]}, ensure_ascii=False), flush=True)
    if not all(checks.values()):
        raise AssertionError("Source fidelity regression; do not mark the document accepted")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--db", type=Path, required=True)
    cli.add_argument("--attachments", type=Path, required=True)
    args = cli.parse_args()
    with TemporaryDirectory(prefix="rockchip-audit-") as scratch:
        snapshot = Path(scratch) / "original.pdf"
        shutil.copyfile(locate(args.db, args.attachments), snapshot)
        audit(snapshot)


if __name__ == "__main__":
    main()
