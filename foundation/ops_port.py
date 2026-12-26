"""Compatibility shim for ``foundation.ports.ops``."""
from __future__ import annotations

import sys

import foundation.ports.ops as _impl


sys.modules[__name__] = _impl
