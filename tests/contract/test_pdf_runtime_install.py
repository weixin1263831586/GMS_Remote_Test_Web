"""Installer concurrency and failure isolation without downloading dependencies."""

import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def installer(tmp_path):
    scripts = tmp_path / 'scripts/deployment'
    scripts.mkdir(parents=True)
    for name in ('install_pdf_runtime.sh', 'python_runtime.sh'):
        shutil.copyfile(ROOT / 'scripts/deployment' / name, scripts / name)
    interpreter = tmp_path / 'python'
    interpreter.write_text("""#!/usr/bin/env bash
set -eu
if [[ ${1-} == -m && ${2-} == venv ]]; then
    mkdir -p -- "$3/bin"
    touch "$3/pyvenv.cfg"
    cp -- "$0" "$3/bin/python"
elif [[ ${1-} == -m && ${2-} == pip && ${3-} == install ]]; then
    echo install >> "$GMS_TEST_INSTALL_LOG"
    sleep 0.2
elif [[ ${2-} == tools.scripts.testing.audit_pdf_decoder ]]; then
    exit "${GMS_TEST_DECODER_STATUS:-0}"
fi
""")
    interpreter.chmod(0o755)
    base = tmp_path / 'decoder'
    requirements = tmp_path / 'requirements.txt'
    requirements.write_text('revision 1')
    log = tmp_path / 'installs.log'
    env = {
        **os.environ,
        'GMS_PDF_VENV': str(base),
        'GMS_PDF_PYTHON': str(base / 'bin/python'),
        'GMS_PDF_BASE_PYTHON': str(interpreter),
        'GMS_TEST_INSTALL_LOG': str(log),
    }

    def run(**overrides):
        return subprocess.run(
            ['bash', str(scripts / 'install_pdf_runtime.sh')],
            env={**env, **overrides}, capture_output=True, text=True, timeout=10,
        )

    return run, base, log, requirements


def test_concurrent_installs_share_one_candidate(installer):
    run, base, log, _ = installer
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: run(), range(2)))
    assert all(result.returncode == 0 for result in results), [result.stderr for result in results]
    assert base.is_symlink()
    assert log.read_text().splitlines() == ['install']


def test_failed_upgrade_keeps_active_and_previous_versions(installer):
    run, base, _, requirements = installer
    assert run().returncode == 0
    first = base.resolve()
    for revision in (2, 3):
        requirements.write_text(f'revision {revision}')
        assert run().returncode == 0
    current = base.resolve()
    assert current != first and first.is_dir()
    versions = set(current.parent.glob('v.*'))
    requirements.write_text('broken revision')
    assert run(GMS_TEST_DECODER_STATUS='1').returncode == 1
    assert base.resolve() == current
    assert set(current.parent.glob('v.*')) == versions
