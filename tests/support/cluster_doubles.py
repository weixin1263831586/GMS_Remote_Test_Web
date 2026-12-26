"""Cluster service doubles for tests that exercise a port capability.

Other features never hold the cluster repository, so a test that stubs the
cluster service must provide the purpose-scoped capabilities as well as the
repository they read. ``service_double`` builds exactly that: a stand-in for
``foundation.ports.cluster.ClusterServiceContract`` backed by a fake repository,
without a production compatibility path.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from features.cluster.capabilities import DeviceResources, DurableJobs, WorkerInventory


def service_double(repository: Any, **extra: Any) -> SimpleNamespace:
    """Return a cluster service stand-in publishing the three capabilities."""
    service = SimpleNamespace(repository=repository, **extra)
    service.workers = WorkerInventory(repository)
    service.jobs = DurableJobs(repository)
    service.devices = DeviceResources(repository)
    return service
