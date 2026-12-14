#!/usr/bin/env bash
# Trusted-publisher helper. Run only AFTER build_binary_release.py's native
# doctor, isolated production smoke, source-leak and GPG signing checks pass.
set -Eeuo pipefail
umask 077

REPO="weixin1263831586/GMS_Remote_Test_Web"
DIST="${GMS_DIST_DIR:-dist}"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
EXPECTED_REF="${GMS_RELEASE_TARGET_REF:-}"
PRERELEASE=false
fail() { printf 'GitHub Release publish refused: %s\n' "$*" >&2; exit 1; }
usage() {
  cat <<'EOF'
Usage: GMS_RELEASE_SIGNING_KEY=<trusted GPG key ID> \
       ./scripts/release/publish_github_release.sh ARCHIVE [--dist-dir PATH] [--prerelease]

The signed compiled tar.gz, .sha256 and .sig must already exist in dist/.
ARCHIVE may be a path, or a legacy version used only to locate the archive.
The signed manifest owns the actual release version and source commit.
Publishes four release assets: tar.gz, .sha256, .sig, publisher.asc.
The GitHub Release notes include a copyable one-line install command and the
publisher key fingerprint. A user must verify that fingerprint through a trusted
channel before installation. Use --prerelease for test-only builds, paired with
the installer --tag flag (GitHub /releases/latest excludes prereleases).
EOF
}
(($# > 0)) || { usage; exit 2; }
[[ "$1" != "--help" && "$1" != "-h" ]] || { usage; exit 0; }
SELECTOR="$1"; shift
while (($#)); do
  case "$1" in
    --dist-dir) (($# >= 2)) || fail "missing --dist-dir value"; DIST="$2"; shift 2 ;;
    --prerelease) PRERELEASE=true; shift ;;
    --help|-h) usage; exit 0 ;;
    *) fail "unknown option: $1" ;;
  esac
done
for cmd in gh gpg sha256sum python3 git; do
  command -v "$cmd" >/dev/null || fail "$cmd is required"
done
[[ -n "${GMS_RELEASE_SIGNING_KEY:-}" ]] || fail "set GMS_RELEASE_SIGNING_KEY on the trusted build host"
if [[ "$SELECTOR" =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}$ ]]; then
  name="gms-web-app-$SELECTOR-ubuntu22.04-x86_64.tar.gz"
  DIST="$(cd "$DIST" && pwd -P)"
else
  name="$(basename -- "$SELECTOR")"
  DIST="$(cd -- "$(dirname -- "$SELECTOR")" && pwd -P)"
fi
[[ "$name" =~ ^gms-web-app-[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}-ubuntu22\.04-x86_64\.tar\.gz$ ]] || fail "invalid archive name"
for part in "$DIST/$name" "$DIST/$name.sha256" "$DIST/$name.sig"; do
  [[ -s "$part" ]] || fail "signed release artifact missing: $part"
done
python3 - "$DIST/$name.sha256" "$name" <<'PY' || fail "invalid release checksum file"
import pathlib
import re
import sys
data = pathlib.Path(sys.argv[1]).read_bytes()
if not re.fullmatch(rb"[0-9a-fA-F]{64} [ *]" + re.escape(sys.argv[2].encode()) + rb"\n?", data):
    raise SystemExit("checksum must identify exactly the selected archive")
PY
(cd "$DIST" && sha256sum -c "$name.sha256") || fail "release checksum validation failed"
tmp="$(mktemp -d -t gms-release-publish-XXXXXXXX)"
trap 'rm -rf -- "$tmp"' EXIT
gpg --batch --armor --export "$GMS_RELEASE_SIGNING_KEY" > "$tmp/publisher.asc"
[[ -s "$tmp/publisher.asc" ]] || fail "cannot export trusted GPG public key"
fingerprint="$(gpg --batch --with-colons --fingerprint --list-keys "$GMS_RELEASE_SIGNING_KEY" \
  | awk -F: '$1=="fpr" {print toupper($10); exit}')"
[[ "$fingerprint" =~ ^[A-F0-9]{40}$ ]] || fail "invalid publisher fingerprint"
status="$(gpg --batch --status-fd 1 --verify "$DIST/$name.sig" "$DIST/$name" 2>/dev/null)" \
  || fail "detached signature cannot be verified"
printf '%s\n' "$status" | awk -v expected="$fingerprint" \
  '$1=="[GNUPG:]" && $2=="VALIDSIG" && (toupper($3)==expected || toupper($NF)==expected) {ok=1} END {exit !ok}' \
  || fail "release signature is not from selected trusted publisher"

identity="$(python3 "$SCRIPT_DIR/release_identity.py" "$DIST/$name")" || fail "invalid signed release identity"
read -r VERSION REF <<< "$identity"
tag="gms-v$VERSION"
if [[ -n "$EXPECTED_REF" ]]; then
  expected_commit="$(git rev-parse --verify --end-of-options "$EXPECTED_REF^{commit}")" || fail "invalid expected ref"
  [[ "$expected_commit" == "$REF" ]] || fail "expected ref differs from signed source commit"
fi

gh auth status >/dev/null || fail "GitHub CLI is not authenticated"
if gh release view "$tag" --repo "$REPO" >/dev/null 2>&1; then
  fail "release already exists: $tag; do not silently overwrite signed artifacts"
fi
# Create the immutable tag at the signed commit; never reuse a pre-existing
# tag (even if no release exists). A failed upload may leave a tag requiring
# explicit operator review rather than an automatic retarget or overwrite.
gh api --method POST "repos/$REPO/git/refs" -f "ref=refs/tags/$tag" -f "sha=$REF" >/dev/null \
  || fail "cannot create immutable source tag; inspect existing tag or permissions"
# Keep variable expansion for release metadata, but escape Markdown
# backticks so Bash does not treat fenced code blocks as substitutions.
cat > "$tmp/notes.md" <<EOF
## GMS Remote Test Web — compiled independent installation

Target: Ubuntu 22.04 x86_64. This release delivers a compiled runtime, not
the project's plain Python backend source. The front-end and public installer
remain inspectable. Verify publisher fingerprint through a separate trusted channel.

Source commit: $REF

Publisher signing fingerprint:
\`\`\`text
$fingerprint
\`\`\`

### Copy into another server

\`\`\`bash
curl -fsSLo gms-install.sh https://raw.githubusercontent.com/weixin1263831586/GMS_Remote_Test_Web/$REF/scripts/release/install_from_github.sh && bash gms-install.sh --fingerprint $fingerprint --tag $tag
\`\`\`

This command downloads the release archive, SHA-256, detached GPG signature
and publisher public key from GitHub, then verifies them before invoking sudo.
The installer prompts for hostname/port, administrator credentials and optional
Redmine credentials. No source checkout is needed.

See: https://github.com/$REPO/blob/$REF/docs/deployment/compiled-independent-install.md
EOF
args=()
if "$PRERELEASE"; then args+=(--prerelease); fi
gh release create "$tag" "$DIST/$name" "$DIST/$name.sha256" "$DIST/$name.sig" \
  "$tmp/publisher.asc" --repo "$REPO" --verify-tag --title "GMS private compiled $VERSION" \
  --notes-file "$tmp/notes.md" "${args[@]}"
echo "GitHub Release published: https://github.com/$REPO/releases/tag/$tag"
echo "Publisher fingerprint: $fingerprint"
