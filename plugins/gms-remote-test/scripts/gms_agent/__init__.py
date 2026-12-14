"""gms_agent — GMS Agent Runtime Python SDK.

Shared by the MCP server (protocol adapter) and callable directly; the CLI
can migrate to it incrementally without changing its public interface.
"""
from .client import GmsAgentSdk, GmsApiError, GmsClient


__all__ = ["GmsAgentSdk", "GmsApiError", "GmsClient"]
from .version import get_package_version

__version__ = get_package_version()
