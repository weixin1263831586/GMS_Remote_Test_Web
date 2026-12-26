"""Compatibility shim — canonical module is `foundation.task_runtime.progress`."""

import sys as _sys

from foundation.task_runtime import progress as _impl


_sys.modules[__name__] = _impl
