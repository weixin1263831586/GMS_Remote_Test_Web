import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing

from worker.config import WorkerConfig
from worker.runtime import WorkerRuntime


def config(root):
    return WorkerConfig(worker_id='test', controller_url='https://controller.invalid',
                        token='synthetic-test-token', data_root=root)


def initialized_columns(root):
    runtime = WorkerRuntime(config(root))
    with closing(runtime.connect()) as conn:
        return {table: {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
                for table in ('commands', 'jobs', 'usbip_assignments')}


def test_worker_initializes_full_schema_and_stamps_user_version(tmp_path):
    runtime = WorkerRuntime(config(tmp_path))
    with closing(runtime.connect()) as conn:
        assert 'operation_id' in {row[1] for row in conn.execute('PRAGMA table_info(jobs)')}
        assert 'controller_synced' in {row[1] for row in conn.execute('PRAGMA table_info(commands)')}
        assert 'generation' in {row[1] for row in conn.execute('PRAGMA table_info(usbip_assignments)')}
        assert conn.execute('PRAGMA user_version').fetchone()[0] == runtime._SCHEMA_VERSION


def test_concurrent_processes_initialize_worker_database(tmp_path):
    with ProcessPoolExecutor(max_workers=3, mp_context=multiprocessing.get_context('spawn')) as pool:
        results = list(pool.map(initialized_columns, [tmp_path] * 3))
    assert all('operation_id' in result['jobs'] and 'controller_synced' in result['commands']
               and 'generation' in result['usbip_assignments'] for result in results)
