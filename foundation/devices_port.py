"""Compatibility shim for ``foundation.ports.devices``."""
from __future__ import annotations

import sys

import foundation.ports.devices as _impl


sys.modules[__name__] = _impl
