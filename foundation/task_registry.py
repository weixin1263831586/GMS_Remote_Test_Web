"""Compatibility shim — canonical module is `foundation.task_runtime.registry`."""

import sys as _sys

from foundation.task_runtime import registry as _impl


_sys.modules[__name__] = _impl
