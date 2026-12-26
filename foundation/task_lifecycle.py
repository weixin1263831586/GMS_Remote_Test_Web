"""Compatibility shim — canonical module is `foundation.task_runtime.lifecycle`."""

import sys as _sys

from foundation.task_runtime import lifecycle as _impl


_sys.modules[__name__] = _impl
