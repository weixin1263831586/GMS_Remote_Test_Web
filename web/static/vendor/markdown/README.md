# Markdown browser dependencies

Local browser builds: markdown-it 15.0.3, DOMPurify 3.4.18, highlight.js 11.12.0. No browser CDN is required. The license files and integrity manifest record upstream origins and SHA-256 digests. markdown-it is bundled as a classic browser script with esbuild 0.25.12; the npm lockfile records resolved transitive versions. Rebuild from the checked-in npm lockfile and pinned integrity values with `python tools/scripts/maintenance/prepare_markdown_vendor.py`; normal installation and startup use the committed assets without npm.

Application entrypoint: web/static/js/markdown-renderer.js. Raw HTML is disabled and generated HTML passes a restrictive DOMPurify allowlist. Untrusted Markdown images do not automatically fetch URLs. Highlighting uses explicit supported language identifiers and bounded code size. Source documents and retrieval/indexing content are not rewritten by the display layer.
