# tools

`tools/` contains external tools, packaged utilities, and project
maintenance tooling required by GMS_Remote_Test_Web.

## Directory semantics: `scripts/` vs `tools/scripts/`

Script locations follow their execution lifecycle:

- `scripts/` (repo root) — **runtime / deployment scripts**: executed by
  the product itself or by production deployment / Worker install / backup
  / release procedures (e.g. `install_cluster_worker.sh`,
  `native/build_adbproxy_rs.sh`, `backup/gms_backup.py`, `run_GSI_Burn.sh`,
  `security/check_source_secrets.py`). They ship with a running system.
- `tools/scripts/` — **developer and repository-maintenance tooling**: package/doc generation, test harnesses and host maintenance.

Root `scripts/` is grouped into `deployment/` (including `worker/` and `systemd/`), `execution/`, `native/`, `security/`, `backup/`, and `release/`. Repository maintenance scripts belong in `tools/scripts/<category>/`; check callers and release packaging before moving a helper.

## Top-level directories

Third-party or independently maintained tools may live directly under
`tools/`, for example:

- `adbproxy-rs/`
- `android-internals-wiki/` — local clone; do not commit its contents
  (refresh with `tools/scripts/maintenance/update_android_internals_wiki.sh`)
- `GMS-Host-Tools/`
- `gms-worker-native/`
- `jadx/`
- `tesseract/`
- `upgrade_tool/` — vendored Rockchip upgrade binary

Top-level data/binary files (`jq-linux-amd64`, `misc.img`,
`scrcpy-linux-x86_64-*.tar.gz`) are packaged utilities
served to clients via `features/system/utility_tools_api.py` (stable
`tool_id` manifest — files may move under `tools/` without UI changes).

## Upstream sources & provenance

Third-party tools use the following layout:

- Tools maintained in a local GMS fork keep only their executable artifacts
  plus their own provenance manifest (`<name>.provenance.json`); source clones
  are **never committed** to this repository.
- JADX is intentionally different: Git keeps only its Apache-2.0 LICENSE,
  NOTICE and provenance manifest. Its pinned upstream CLI archive is fetched
  on the first APK analysis and cached outside `GMS_DATA_ROOT`.

| Tool | git 里保留 | Source / Release | Upstream |
|---|---|---|---|
| `usbip/` | `usbipd` + `usbipd.provenance.json` | weixin1263831586/usbip | jiegec/usbip |
| `adbproxy-rs/` | `adbproxy-rs.provenance.json` + `dist/` | weixin1263831586/adbproxy-rs | Ken-u/adbproxy-rs |
| `jadx/` | `jadx.provenance.json` + `LICENSE` + `NOTICE`（运行时按需下载，不提交二进制） | skylot/jadx v1.5.6 release | skylot/jadx |
| `android-internals-wiki/` | nothing (gitignored clone) | weixin1263831586/android-internals-wiki | Gracker/android-internals-wiki |

When updating a tool: pin the upstream release URL, published archive SHA256,
version and exact extracted runtime file list in its provenance manifest.
Runtime tools such as JADX are downloaded only when their feature is first
used; verify the archive before extraction and install atomically into the
persistent user cache (`~/.cache/gms-remote-test`, overridable with
`GMS_JADX_CACHE_DIR`). Keep tool caches outside `GMS_DATA_ROOT`, which is
backed up as persistent business state. Do not commit downloaded binaries.
`sha256` integrity is gated uniformly by
`tests/architecture/test_tool_provenance.py` (`artifact_sha256` maps in
directory manifests plus `tools/utilities.provenance.json` for the
root-level packaged binaries; `tests/test_usbipd_provenance.py` keeps the
dedicated usbipd check); directory contents and provenance
presence are gated by `tests/architecture/test_tools_layout.py`.
Tracked legal/provenance files continue to use the repository SHA256 generator.
Runtime download checksums are release metadata and must be updated together
with the downloader constants and their contract tests.

## Project-maintained scripts

Developer/maintenance Python/Shell scripts live under `tools/scripts/`
(runtime/deployment scripts belong in the repo-root `scripts/` — see
"Directory semantics" above), categorized as:

| Directory | Contents |
|---|---|
| `scripts/agent/` | Agent package toolchain: `audit_contract.py` → `sync_package.py` → `build_package.py` → `release.py` → `dev.py` |
| `scripts/docs/` | Documentation generators (`generate_cli_docs.py`, `generate_guide_screenshots.py`) |
| `scripts/maintenance/` | Repo maintenance (`audit_repository_inventory.py`, `generate_tool_provenance_sha256.py`, `gms_bulletin_diagnostics.py`, `prepare_markdown_vendor.py`, `redmine_seed_ime_cases.py`, `update_size_baseline.py`, `update_android_internals_wiki.sh`) |
| `scripts/testing/` | Manual test & live audit harnesses (`transport_soak.py`, `audit_*_live.py`, `audit_personal_rag.py`, `audit_unified_gms_scan.py`, `audit_update_center_sources.py`) and visual regression (`capture_modal_gallery.py`, `refactor_visual_parity.py`) |
| `scripts/utilities/` | User-downloadable utilities (served via stable tool IDs) |
| `scripts/_common.py` | Shared helpers (`find_repo_root`) — never run directly |

Do not add new standalone `.py`/`.sh` files directly to `tools/` — the
architecture gate `tests/architecture/test_tools_layout.py` fails on them.

## Repo-root resolution

Scripts must never hard-code `Path(__file__).parents[N]` for the repo root
(the category subdirectories may be reorganized). Use the structural
lookup in `tools/scripts/_common.py`:

```python
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _common import find_repo_root

REPO_ROOT = find_repo_root()
```
