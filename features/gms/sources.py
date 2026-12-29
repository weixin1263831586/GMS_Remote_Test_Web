"""The only scan source registry, task-to-source mapping, and lock helpers."""
from contextlib import ExitStack

from foundation.proc.sync import release_sync_lock, sync_lock_busy, try_acquire_sync_lock

from .models import SourceConfig


SOURCES: tuple[SourceConfig, ...] = (
    SourceConfig(
        key='cts_downloads',
        name='CTS Downloads',
        url='https://source.android.com/docs/compatibility/cts/downloads',
        category='test_suite',
        parser='cts_downloads',
    ),
    SourceConfig(
        key='vts_downloads',
        name='VTS, GSIs, and GKIs',
        url='https://docs.partner.android.com/gms/testing/vts',
        category='test_suite',
        parser='vts_downloads',
        auth_required=True,
    ),
    SourceConfig(
        key='gts_downloads',
        name='GTS Downloads',
        url='https://docs.partner.android.com/gms/testing/gts',
        category='test_suite',
        parser='gts_downloads',
        auth_required=True,
    ),
    SourceConfig(
        key='gms_downloads',
        name='GMS Downloads',
        url='https://docs.partner.android.com/gms/building/integrating/gms-download',
        category='gms_package',
        parser='gms_downloads',
        auth_required=True,
    ),
    SourceConfig(
        key='gms_requirements',
        name='GMS Certification Requirements',
        url='https://docs.partner.android.com/gms/policies/domains/reqs',
        category='certification_requirement',
        parser='gms_requirements',
        auth_required=True,
    ),
    SourceConfig(
        key='mainline_preload',
        name='Mainline PRELOAD Release Notes',
        url='https://docs.partner.android.com/mainline/release/release-notes?authuser=2',
        category='mainline_package',
        parser='mainline_release_notes',
        auth_required=True,
    ),
    SourceConfig(
        key='gms_bulletins',
        name='Critical Fix Supplementary Bulletins',
        url='https://docs.partner.android.com/partners/releases/cf',
        category='gms_bulletin',
        parser='gms_bulletins',
        auth_required=True,
    ),
)


SOURCE_KEYS = tuple(s.key for s in SOURCES)
MAINLINE = 'mainline_preload'
TASK_SOURCES = {
    'requirements': ('gms_requirements',),
    'packages': ('gms_downloads',),
    'mainline': (MAINLINE,),
    'artifacts': ('cts_downloads', 'vts_downloads', 'gts_downloads'),
    'bulletins': ('gms_bulletins',),
    'exemptions': (MAINLINE,),
    'security_patches': (MAINLINE,),
}


def select_sources(keys=None):
    wanted = set(keys or SOURCE_KEYS)
    if not wanted <= set(SOURCE_KEYS):
        raise ValueError('unknown scan source')
    return [s for s in SOURCES if s.key in wanted]


def sources_for_tasks(tasks):
    if not tasks or set(tasks) - TASK_SOURCES.keys():
        raise ValueError('invalid scan task selection')
    wanted = {source for task in tasks for source in TASK_SOURCES[task]}
    return [key for key in SOURCE_KEYS if key in wanted]


def source_lock(path, key):
    if key not in SOURCE_KEYS:
        raise ValueError('unknown scan source')
    return path.with_suffix(f'.{key}.sync.lock')


def acquire_sources(path, keys):
    """Acquire the entire requested set or release every partial acquisition."""
    with ExitStack() as rollback:
        descriptors = {}
        for source in select_sources(keys):
            fd = try_acquire_sync_lock(source_lock(path, source.key))
            if fd is None:
                return None
            descriptors[source.key] = fd
            rollback.callback(release_sync_lock, fd)
        rollback.pop_all()
        return descriptors


def release_sources(descriptors):
    for fd in descriptors.values():
        release_sync_lock(fd)


def busy_sources(path):
    """Report held sources without creating lock files or needing write access."""
    return [key for key in SOURCE_KEYS if sync_lock_busy(source_lock(path, key))]
