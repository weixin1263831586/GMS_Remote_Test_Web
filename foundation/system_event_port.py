"""Compatibility shim for ``foundation.ports.system_event``."""
from __future__ import annotations

import sys

import foundation.ports.system_event as _impl


sys.modules[__name__] = _impl
