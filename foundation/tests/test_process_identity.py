"""Process identity proves a lease holder is gone, including an unreaped zombie."""
import os
import subprocess
import sys
import time

from foundation.proc.processes import process_identity_matches, process_start_token


def test_live_process_matches_only_its_own_start_time():
    pid = os.getpid()
    token = process_start_token(pid)
    assert token
    assert process_identity_matches(str(pid), token)
    assert not process_identity_matches(str(pid), '1')


def test_reaped_process_is_not_alive():
    child = subprocess.Popen([sys.executable, '-c', 'pass'])
    child.wait()
    assert not process_identity_matches(str(child.pid), '')


def test_unreaped_zombie_cannot_hold_a_lease():
    """A zombie still answers kill(0); it no longer executes, so it is gone."""
    child = subprocess.Popen([sys.executable, '-c', 'pass'])
    try:
        token = ''
        for _ in range(100):
            state = ''
            try:
                with open(f'/proc/{child.pid}/stat', encoding='utf-8') as handle:
                    state = handle.read().rsplit(')', 1)[-1].split()[0]
            except OSError:
                break
            if state == 'Z':
                token = process_start_token(child.pid)
                break
            time.sleep(0.02)
        assert state == 'Z', 'child did not become an unreaped zombie'
        assert process_start_token(child.pid)
        assert not process_identity_matches(str(child.pid), token)
    finally:
        child.wait()
