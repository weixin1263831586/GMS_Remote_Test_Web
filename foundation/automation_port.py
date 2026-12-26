"""Compatibility shim for ``foundation.ports.automation``."""
from __future__ import annotations

import sys

import foundation.ports.automation as _impl


sys.modules[__name__] = _impl
