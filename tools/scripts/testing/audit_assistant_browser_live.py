"""Replay actual Assistant UI questions on the registered lab Controller.

No mocked routes, model replacement, device actions, or production restart.
The configured test identity must already own the three exact guide revisions.
Screenshots and transcripts stay in a 0700 local directory. Only check names,
timings and pass/fail states leave the host.
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from .resolve_soak_host_config import resolve


GUIDE_COMMIT = "5b2dc3d2374c2a41b1a973249bbe6769583e1c55"
GUIDES = (
    "Android_GMS_Developer_Guide_CN.md",
    "Rockchip_Developer_Guide_Android_Package_Registration_CN.md",
    "Rockchip_Developer_Guide_Android_VBA_CN.md",
)
CDD = "https://source.android.com/docs/compatibility/17/android-17-cdd"
PARTNER = "https://docs.partner.android.com/gms/policies/domains/reqs"
# Each group is an independent necessary literal or alternative. This is
# a regression gate, not independent human semantic adjudication.
CASES = (
    ("patch_level", "安全补丁等级查询", 5, (("ro.build.version.security_patch",),), "personal"),
    ("lock", "设备锁定命令", 20,
     (("fastboot oem at-lock-vboot",), ("fastboot oem board:lock",)), "personal"),
    ("unlock", "设备解锁命令", 20,
     (("fastboot oem at-unlock-vboot",), ("fastboot oem board:unlock",)), "personal"),
    ("vba", "VBA机制", 20,
     (("BUILD_WITH_VBA",), ("vendor_storage_read", "vendor storage", "Vendor Storage"),
      ("vba_region_rules.json",)), "personal"),
    ("adv", "ADV问题怎么解决", 20,
     (("rksignature_all",), ("rkbuild_mkbts",), ("Export Data",), ("ADC",),
      ("rksignature_csv",), ("rksignature_verify",), ("Partner",), ("复扫", "重新扫描")), "personal"),
    ("grf_ssi", "GRF SSI固件", 20,
     (("GRF",), ("SSI",), ("Android 14",), ("Android 16",), ("RK3572",)), "personal"),
    ("ftp", "安全补丁FTP服务器", 5, (("ftp://ftp.rock-chips.com",),), "personal"),
    ("mainline", "Mainline包补丁地址", 5,
     (("https://docs.partner.android.com/mainline/release/release-notes",),), "personal"),
    ("cdd_vulkan", "根据 Android 17 CDD，7.1.4.2/H-2-1 对手持设备 Vulkan 的要求及适用条件是什么？", 20,
     (("Vulkan 1.1",), ("64",), ("isLowRamDevice", "Low RAM"), ("false", "非低内存"),
      ("H-2-1",)), "cdd"),
    ("gms_ram", "过GMS认证，Android16设备RAM要求，Go版本和非Go版本", 5,
     (("3 GB", "3GB"), ("4 GB", "4GB"), ("Low RAM",), ("Go",), ("GMS-10.0-001",)), "partner"),
)


def normalized(text):
    return str(text or "").replace("\r\n", "\n").lstrip("\ufeff").strip()


def digest(text):
    return hashlib.sha256(normalized(text).encode()).hexdigest()


def guide_manifest():
    result = {}
    for name in GUIDES:
        text = subprocess.check_output(
            ["git", "show", GUIDE_COMMIT + ":docs/" + name], text=True, encoding="utf-8",
        )
        result[name] = (text.splitlines()[0].lstrip("# ").strip(), digest(text))
    return result


def data(response):
    if not response.ok:
        raise RuntimeError("HTTP request failed")
    payload = response.json()
    if payload.get("success") is False:
        raise RuntimeError("Application request failed")
    return payload.get("data") or {}


def local_base(value):
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Invalid lab origin")
    if parsed.path not in {"", "/"}:
        raise ValueError("Lab origin must not contain path")
    if parsed.hostname != "localhost":
        address = ipaddress.ip_address(parsed.hostname or "")
        if not (address.is_private or address.is_loopback) or address.is_unspecified:
            raise ValueError("Lab origin must be local/private")
    return value.rstrip("/")


def verify_guides(context, base):
    docs = data(context.request.get(base + "/api/knowledge/docs?limit=500")).get("docs", [])
    found = {}
    for name, (title, expected) in guide_manifest().items():
        matched = False
        for row in docs:
            if row.get("title") not in {title, name, Path(name).stem}:
                continue
            document = data(context.request.get(base + "/api/knowledge/docs/" + row["doc_id"]))
            if expected in {digest(document.get("raw_content")), digest(document.get("content_md"))}:
                matched = True
                break
        found[name] = matched
    return found


def check_answer(case, answer, steps, source_urls, source_count, policy_table):
    key, _, budget, groups, kind = case
    folded = answer.casefold()
    checks = {f"fact_{index + 1}": any(value.casefold() in folded for value in group)
              for index, group in enumerate(groups)}
    checks["no_operational_plan"] = not any(
        word in steps for word in ("列出当前有效的固件分享", "获取Android设备列表", "获取 Android 设备列表",
                                   "执行设备锁定", "开始烧写", "任务执行")
    )
    checks["no_internal_index_fields"] = "coverage_complete" not in answer and "model_unavailable" not in answer
    if kind == "personal":
        checks["source"] = source_count > 0
        checks["knowledge_path"] = "知识证据检索" in steps
    elif kind == "cdd":
        checks["source"] = any(url.startswith(CDD) for url in source_urls) or CDD in answer
    else:
        checks["source"] = any(url.startswith(PARTNER) for url in source_urls)
        checks["policy_table"] = policy_table > 0
        checks["classification_boundary"] = bool(re.search(r"不等同|不能仅凭|不能替代|不代表|仍需核验", answer))
    if key == "lock":
        # A lock query must not instruct the user to unlock first.
        checks["requested_direction"] = "at-unlock-vboot" not in answer and "board:unlock" not in answer
    if key == "unlock":
        checks["requested_direction"] = "at-lock-vboot" not in answer and "board:lock" not in answer
    if key == "ftp":
        # Check display does not contain the internal redaction marker.
        checks["credential_display"] = "REDACTED" not in answer
    return checks, budget


def replay(page, case, report_dir):
    key, question, _, _, kind = case
    page.locator('#page-agent [data-click="newAgentSession"]').click()
    page.locator("#agent-input").fill(question)
    started = time.monotonic()
    page.locator('#page-agent [data-click="sendAgentMessage"][data-a0="false"]').click()
    page.wait_for_function("""() => {
        const s = typeof agentCurrentSession !== 'undefined' && agentCurrentSession;
        return s && s.messages?.some(m => m.role === 'assistant')
            && !['thinking','running','monitoring','analyzing'].includes(s.status);
    }""", timeout=150000)
    message = page.locator(".agent-message.assistant").last
    message.wait_for(state="visible")
    if kind == "partner":
        button = message.locator("[data-gms-policy-query]")
        button.wait_for(state="visible")
        button.click()
        message.locator("table tbody tr").first.wait_for(state="visible", timeout=30000)
    elapsed = round((time.monotonic() - started) * 1000)
    answer = message.inner_text()
    steps = page.locator("#agent-steps").inner_text()
    sources = message.locator(".agent-knowledge-sources .agent-source-row").count()
    links = message.locator("a[href]").evaluate_all("(nodes) => nodes.map(n => n.href)")
    checks, budget = check_answer(case, answer, steps, links, sources, message.locator("table").count())
    checks["no_selection_form"] = message.locator("select").count() == 0
    checks["no_raw_table_row"] = not bool(re.search(r"(?m)^\s*\|.+\|(?:\s*\[\d+\])?\s*$", answer))
    page.screenshot(path=str(report_dir / (key + ".png")))
    # Full output is private and local; do not add it to Actions artifacts.
    (report_dir / (key + ".json")).write_text(json.dumps({
        "question": question, "answer": answer, "steps": steps, "elapsed_ms": elapsed,
        "checks": checks,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"case": key, "elapsed_ms": elapsed, "target_ms": budget * 1000,
            "target_met": elapsed <= budget * 1000, "checks": checks, "passed": all(checks.values())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--controller", type=Path, required=True)
    parser.add_argument("--summary", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    report = {"schema": 1, "checkout_sha": os.getenv("GITHUB_SHA", ""),
              "host_checkout_sha": subprocess.check_output(
                  ["git", "-C", str(args.controller), "rev-parse", "HEAD"], text=True).strip(),
              "cases": [], "guides": {}, "authentication": "not_attempted",
              "assessment": "literal_checks_not_independent_semantic_review"}
    run_id = os.environ["GITHUB_RUN_ID"] + "-" + os.environ["GITHUB_RUN_ATTEMPT"]
    if not re.fullmatch(r"\d+-\d+", run_id):
        raise ValueError("Invalid run identity")
    report_dir = args.controller / "data" / "assistant-browser-audit" / run_id
    report_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    try:
        config, _ = resolve(args.controller / "configs" / "local", dict(os.environ))
        base = local_base(config.get("GMS_SOAK_BASE_URL", ""))
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            # The lab Controller commonly uses its own certificate. Never
            # disable TLS checks for arbitrary public hosts.
            context = browser.new_context(ignore_https_errors=True, viewport={"width": 1792, "height": 856})
            token = config.get("GMS_SOAK_SESSION_TOKEN")
            if token:
                context.add_cookies([{"name": "gms_session", "value": token, "url": base}])
            else:
                user = config.get("GMS_SOAK_USERNAME")
                password = config.get("GMS_SOAK_PASSWORD")
                if not user or not password:
                    raise RuntimeError("No configured test identity")
                data(context.request.post(base + "/api/auth/login", data={"username": user, "password": password}))
            report["guides"] = verify_guides(context, base)
            report["authentication"] = "verified"
            page = context.new_page()
            # Only allow read-only questions via the ordinary send button.
            # Prevent any other browser-originated mutation or cross-origin
            # navigation from the lab UI. Backend tool permissions remain authoritative.
            def guard(route):
                request = route.request
                url = urlsplit(request.url)
                origin = urlsplit(base)
                if (url.scheme, url.netloc) != (origin.scheme, origin.netloc):
                    route.abort()
                elif request.method in {"GET", "HEAD", "OPTIONS"}:
                    route.continue_()
                elif request.method == "POST" and url.path == "/api/agent/chat":
                    payload = request.post_data_json
                    if (isinstance(payload, dict) and payload.get("execute") is False
                            and not payload.get("action") and payload.get("message") in {case[1] for case in CASES}):
                        route.continue_()
                    else:
                        route.abort()
                else:
                    route.abort()
            page.route("**/*", guard)
            page.goto(base, wait_until="domcontentloaded")
            page.locator('.sidebar-item[data-page="agent"]').click()
            page.locator("#agent-input").wait_for(state="visible")
            for case in CASES:
                if case[-1] == "personal" and not all(report["guides"].values()):
                    report["cases"].append({"case": case[0], "passed": False,
                                            "blocked": "exact_guides_not_owned_by_test_identity"})
                    continue
                try:
                    row = replay(page, case, report_dir)
                except Exception as exc:
                    row = {"case": case[0], "passed": False, "error_type": type(exc).__name__}
                report["cases"].append(row)
                print("ASSISTANT_CASE=" + json.dumps(row, ensure_ascii=True), flush=True)
            browser.close()
    except Exception as exc:
        report["error_type"] = type(exc).__name__
    finally:
        args.summary.write_text(json.dumps(report, ensure_ascii=True, indent=2), encoding="utf-8")
        print("ASSISTANT_SUMMARY=" + json.dumps(report, ensure_ascii=True), flush=True)
    # Production checkout may lag the branch; never label it current-code evidence.
    return int(not all(report["guides"].values()) or len(report["guides"]) != 3
               or len(report["cases"]) != len(CASES) or not all(row["passed"] for row in report["cases"])
               or report["host_checkout_sha"] != report["checkout_sha"])


if __name__ == "__main__":
    raise SystemExit(main())
