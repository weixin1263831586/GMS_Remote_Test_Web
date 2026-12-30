"""Bounded public HTTPS document retrieval using the shared outbound boundary."""

from __future__ import annotations

import ipaddress
import re
import time
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request

from foundation.net.outbound import create_http_session, open_outbound, resolve_outbound_target
from foundation.security import partner_android


MAX_BYTES = 12 * 1024 * 1024
TIMEOUT = 15
PARTNER_DOC_HOST = 'docs.partner.android.com'
MAX_PARTNER_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


class PartnerAuthRequiredError(ValueError):
    """Raised when a Partner document fetch lacks a valid browser session."""

    def __init__(self, message: str, *, browser_opened: bool = False) -> None:
        super().__init__(message)
        self.browser_opened = browser_opened


def validate_url(url: str) -> str:
    if len(url) > 2048 or any(ord(c) < 33 for c in url):
        raise ValueError('Invalid document URL')
    parts = urlsplit(url)
    host = parts.hostname or ''
    if (
        parts.scheme != 'https'
        or parts.username
        or parts.password
        or parts.port not in (None, 443)
        or not re.fullmatch(r'[a-zA-Z0-9.-]+', host)
        or '.' not in host
        or parts.fragment
        or '\\' in url
    ):
        raise ValueError('Only public HTTPS document URLs are allowed')
    if host.lower().rstrip('.') == 'accounts.google.com':
        raise ValueError('Authentication login URL is not a valid knowledge source')
    if parts.query:
        raise ValueError('Public document URLs must not contain query parameters')
    return host


def _target(url):
    validate_url(url)
    target = resolve_outbound_target(url)
    if any(ipaddress.ip_address(addr).is_multicast for addr in target.addresses):
        raise ValueError('Non-public destination rejected')
    return target


def public_addresses(host: str) -> list[str]:
    return list(_target(f'https://{host}/').addresses)


def _validate_partner_redirect_url(next_url: str) -> str:
    """Validate one Partner redirect hop against HTTPS, host allowlist, and public IP rules."""
    parts = urlsplit(next_url)
    host = (parts.hostname or '').lower().rstrip('.')
    if (
        parts.scheme != 'https'
        or parts.username
        or parts.password
        or parts.port not in (None, 443)
        or host != PARTNER_DOC_HOST
    ):
        raise ValueError('Unexpected redirect target for Partner document')
    target = resolve_outbound_target(next_url)
    if any(ipaddress.ip_address(addr).is_multicast for addr in target.addresses):
        raise ValueError('Non-public destination rejected')
    return next_url


def _fetch_partner_html(
    url: str,
    *,
    etag: str = '',
    modified: str = '',
    allow_auto_login: bool = False,
) -> tuple[bytes | None, str, str]:
    headers = {
        'User-Agent': partner_android.USER_AGENT,
        'Accept': 'text/html,application/xhtml+xml',
        'Accept-Language': 'en',
        'Accept-Encoding': 'identity',
    }
    if etag:
        headers['If-None-Match'] = etag
    if modified:
        headers['If-Modified-Since'] = modified
    with create_http_session() as session:
        partner_android.load_browser_cookies(
            session,
            url=url,
            cookie_file=None,
            cookie_header=None,
            browser='auto',
            verbose=False,
        )
        current_url = url
        for _hop in range(MAX_PARTNER_REDIRECTS + 1):
            response = session.get(
                current_url,
                headers=headers,
                timeout=TIMEOUT,
                allow_redirects=False,
                stream=True,
            )
            try:
                status_code = int(getattr(response, 'status_code', 0) or 0)
                if status_code in _REDIRECT_STATUSES:
                    location = str((getattr(response, 'headers', None) or {}).get('Location') or '').strip()
                    if not location:
                        raise ValueError(f'HTTP {status_code} redirect missing Location')
                    next_url = urljoin(current_url, location)
                    next_host = (urlsplit(next_url).hostname or '').lower().rstrip('.')
                    if next_host == 'accounts.google.com' or partner_android.is_auth_failure(status_code, next_url):
                        login_url = partner_android.build_login_url(url)
                        opened = partner_android.launch_login_browser(
                            login_url,
                            reason=f'knowledge web source HTTP {status_code}',
                            auto_login=True if allow_auto_login else None,
                        )
                        raise PartnerAuthRequiredError(
                            'Partner authentication required; sign in on host Firefox and retry',
                            browser_opened=opened,
                        )
                    current_url = _validate_partner_redirect_url(next_url)
                    continue

                if partner_android.is_auth_failure(status_code, str(response.url)):
                    login_url = partner_android.build_login_url(url)
                    opened = partner_android.launch_login_browser(
                        login_url,
                        reason=f'knowledge web source HTTP {status_code}',
                        auto_login=True if allow_auto_login else None,
                    )
                    raise PartnerAuthRequiredError(
                        'Partner authentication required; sign in on host Firefox and retry',
                        browser_opened=opened,
                    )
                final_host = (urlsplit(str(response.url)).hostname or '').lower().rstrip('.')
                if final_host != PARTNER_DOC_HOST:
                    raise ValueError('Unexpected redirect target for Partner document')
                if status_code == 304:
                    return None, etag, modified
                if status_code != 200:
                    raise ValueError(f'HTTP {status_code}')
                content_type = str(response.headers.get('Content-Type') or '').split(';', 1)[0].strip().lower()
                if content_type not in {'text/html', 'application/xhtml+xml'}:
                    raise ValueError('Unsupported document content type')
                if callable(getattr(response, 'iter_content', None)):
                    chunks = bytearray()
                    for chunk in response.iter_content(chunk_size=65536):
                        if not chunk:
                            continue
                        chunks.extend(chunk)
                        if len(chunks) > MAX_BYTES:
                            raise ValueError('Document exceeds size limit')
                    body = bytes(chunks)
                else:
                    body = bytes(response.content or b'')
                    if len(body) > MAX_BYTES:
                        raise ValueError('Document exceeds size limit')
                return body, str(response.headers.get('ETag') or ''), str(response.headers.get('Last-Modified') or '')
            finally:
                close_fn = getattr(response, 'close', None)
                if callable(close_fn):
                    close_fn()
        raise ValueError('Too many redirects for Partner document')


def fetch_html(url: str, *, etag: str = '', modified: str = '', allow_auto_login: bool = False):
    target = _target(url)
    host = (urlsplit(url).hostname or '').lower().rstrip('.')
    if host == PARTNER_DOC_HOST:
        return _fetch_partner_html(
            url,
            etag=etag,
            modified=modified,
            allow_auto_login=allow_auto_login,
        )
    headers = {
        'Accept': 'text/html',
        'Accept-Language': 'en',
        'Accept-Encoding': 'identity',
        'User-Agent': 'GMS-Remote-Test-Knowledge/1.0',
    }
    if etag:
        headers['If-None-Match'] = etag
    if modified:
        headers['If-Modified-Since'] = modified
    deadline = time.monotonic() + TIMEOUT
    try:
        response = open_outbound(Request(url, headers=headers), target, timeout=TIMEOUT)
    except HTTPError as exc:
        with exc:
            if exc.code == 304:
                return None, etag, modified
            raise ValueError(f'HTTP {exc.code}; redirects are not followed') from exc
    with response:
        if response.status != 200:
            raise ValueError(f'HTTP {response.status}')
        if response.headers.get_content_type() not in {'text/html', 'application/xhtml+xml'}:
            raise ValueError('Unsupported document content type')
        if response.headers.get('Content-Encoding', 'identity').lower() != 'identity':
            raise ValueError('Unsupported content encoding')
        chunks = bytearray()
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError('Document fetch deadline exceeded')
            block = response.read1(65536)
            if not block:
                break
            chunks.extend(block)
            if len(chunks) > MAX_BYTES:
                raise ValueError('Document exceeds size limit')
        return bytes(chunks), response.headers.get('ETag', ''), response.headers.get('Last-Modified', '')
