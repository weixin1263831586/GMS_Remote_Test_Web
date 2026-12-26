"""noVNC URL construction shared by the system desktop and device screens."""

from __future__ import annotations

from http.client import HTTPConnection, HTTPException


NOVNC_WEB_PORT = 6080


def novnc_url(
    host: str,
    *,
    web_port: int = NOVNC_WEB_PORT,
    autoconnect: bool = True,
    resize: str = 'scale',
) -> str:
    """Return a noVNC URL with autoconnect and scaling mode preset.

    The *resize* query parameter maps to noVNC's 'resize' setting:
      - 'off'     -> no scaling
      - 'scale'   -> local scaling
      - 'remote'  -> remote resizing
    """
    params = []
    if autoconnect:
        params.append('autoconnect=true')
    if resize:
        params.append(f'resize={resize}')
    if params:
        return f'http://{host}:{web_port}/vnc.html?{"&".join(params)}'
    return f'http://{host}:{web_port}/vnc.html'


def novnc_http_ready(host: str = "127.0.0.1", port: int = NOVNC_WEB_PORT, *,
                     source_address: tuple[str, int] | None = None) -> bool:
    """Check the noVNC web application, not just its listening socket."""
    connection = HTTPConnection(host, port, timeout=1, source_address=source_address)
    try:
        connection.request("GET", "/vnc.html")
        response = connection.getresponse()
        return response.status == 200 and b"novnc" in response.read(32768).lower()
    except (OSError, HTTPException):
        return False
    finally:
        connection.close()
