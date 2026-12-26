"""Compatibility shim — canonical module is `foundation.task_runtime.execution`."""

import sys as _sys

from foundation.task_runtime import execution as _impl


_sys.modules[__name__] = _impl
