"""Compatibility shim — canonical module is `foundation.task_runtime.tasks`."""

import sys as _sys

from foundation.task_runtime import tasks as _impl


_sys.modules[__name__] = _impl
