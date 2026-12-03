"""Prepare pinned, offline browser assets from official npm tarballs (no lifecycle scripts)."""
from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _common import find_repo_root


ROOT = find_repo_root()
DEST = ROOT / "web/static/vendor/markdown"
PACKAGES = {
    "dompurify@3.4.18": {
        "dist/purify.min.js": "purify.min.js",
        "LICENSE": "dompurify.LICENSE",
        "LICENSE-MPL": "dompurify.LICENSE-MPL",
    },
    "@highlightjs/cdn-assets@11.12.0": {
        "highlight.min.js": "highlight.min.js",
        "LICENSE": "highlight.LICENSE",
    },
}


def bundle_markdown_it(work, files, manifest):
    """Bundle the official ES module package for classic browser scripts."""
    root = work / "build"
    root.mkdir()
    lock = (DEST / "markdown-it.package-lock.json").read_bytes()
    dependencies = json.loads(lock)["packages"][""]["dependencies"]
    if dependencies != {"markdown-it": "15.0.3", "esbuild": "0.25.12"}:
        raise ValueError("Unexpected pinned Markdown build dependencies")
    (root / "package.json").write_text(
        json.dumps({"name": "build", "private": True, "dependencies": dependencies}), encoding="utf-8")
    (root / "package-lock.json").write_bytes(lock)
    subprocess.run(["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund",
                    "--registry=https://registry.npmjs.org"], cwd=root, check=True)
    (root / "entry.js").write_text(
        "import MarkdownIt from 'markdown-it'; window.markdownit = MarkdownIt;", encoding="utf-8")
    subprocess.run(["node", "-e",
                    "require('esbuild').buildSync({entryPoints:['entry.js'],bundle:true,"
                    "format:'iife',platform:'browser',minify:true,legalComments:'inline',"
                    "outfile:'markdown-it.min.js',target:'es2020'})"], cwd=root, check=True)
    lock = (root / "package-lock.json").read_bytes()
    notices = []
    for name in sorted(json.loads(lock)["packages"]):
        if not name or not name.startswith("node_modules/"):
            continue
        directory = root / name
        if not directory.is_dir():
            continue
        licenses = sorted(path for path in directory.iterdir()
                          if path.is_file() and path.name.upper().startswith(("LICENSE", "COPYING", "NOTICE")))
        for license_path in licenses:
            notices.append(f"\n--- {name}/{license_path.name} ---\n" +
                           license_path.read_text(encoding="utf-8", errors="replace"))
    files["markdown-it.min.js"] = (root / "markdown-it.min.js").read_bytes()
    files["markdown-it.LICENSE"] = "\n".join(notices).encode()
    files["markdown-it.package-lock.json"] = lock
    manifest["markdown-it@15.0.3"] = {
        "build": "esbuild@0.25.12",
        "files": {name: hashlib.sha256(files[name]).hexdigest()
                  for name in ("markdown-it.min.js", "markdown-it.LICENSE", "markdown-it.package-lock.json")},
    }


def main():
    files = {}
    manifest = {}
    pinned = json.loads((DEST / "manifest.json").read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory() as temporary:
        work = Path(temporary)
        bundle_markdown_it(work, files, manifest)
        for package, members in PACKAGES.items():
            result = subprocess.run(
                ["npm", "pack", "--ignore-scripts", "--json", "--registry=https://registry.npmjs.org", package],
                cwd=work, capture_output=True, check=True, text=True,
            )
            info = json.loads(result.stdout)[0]
            archive = work / Path(info["filename"]).name
            expected = pinned[package]["integrity"]
            if info["integrity"] != expected:
                raise ValueError(f"Unexpected registry integrity: {package}")
            actual = "sha512-" + base64.b64encode(hashlib.sha512(archive.read_bytes()).digest()).decode()
            if actual != expected:
                raise ValueError(f"Package integrity mismatch: {package}")
            with tarfile.open(archive, "r:gz") as tar:
                for source, target in members.items():
                    member = tar.getmember("package/" + source)
                    if not member.isfile():
                        raise ValueError(f"Not a regular file: {source}")
                    stream = tar.extractfile(member)
                    if stream is None:
                        raise ValueError(f"Missing package file: {source}")
                    files[target] = stream.read()
            manifest[package] = {"integrity": expected, "files": {
                target: hashlib.sha256(files[target]).hexdigest() for target in members.values()
            }}
    DEST.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (DEST / name).write_bytes(data)
    (DEST / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
