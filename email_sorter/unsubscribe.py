"""One-click unsubscribe (RFC 8058): a POST of "List-Unsubscribe=One-Click" to the sender's https link.

Only sent when you confirm it in the admin UI. The link comes from a mail, so it is only followed to a
public address - never into your own network - and without cookies, redirects or other context. The name is
resolved once and the connection goes to the address that was checked.
"""
from __future__ import annotations

import ipaddress
import logging
import socket
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter

from . import __version__
from .i18n import _

log = logging.getLogger(__name__)

TIMEOUT = 15  # seconds


class UnsubscribeError(Exception):
    pass


def one_click_link(links: list[str]) -> str | None:
    return next((link for link in links if link.lower().startswith("https://")), None)


def _public(host: str, port: int) -> list[str]:
    """The addresses the host resolves to, once; raises unless every one of them is a public one."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise UnsubscribeError(_("Could not reach %(host)s: %(error)s", host=host, error=e)) from None
    addresses: list[str] = []
    for info in infos:
        address = str(info[4][0]).split("%")[0]
        if not ipaddress.ip_address(address).is_global:
            raise UnsubscribeError(_("%(host)s is not a public address; Sortroom does not send the request there.",
                                     host=host))
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise UnsubscribeError(_("Could not reach %(host)s: %(error)s", host=host, error="no address"))
    return addresses


class _Pinned(HTTPAdapter):
    """Connects to the address that was checked, not to whatever the name resolves to a moment later (a hostile
    name server could answer a public address for the check and a private one for the connection). The request
    goes to that address; the host name stays what is asked for in the TLS handshake (SNI and the certificate
    check) and in the Host header."""

    def __init__(self, host: str, address: str):
        self.host, self.address = host, address
        super().__init__(max_retries=0)

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, server_hostname=self.host, **kwargs)

    def send(self, request, **kwargs):
        parts = urlsplit(request.url or "")
        request.headers["Host"] = parts.netloc.rpartition("@")[2]
        ip = f"[{self.address}]" if ":" in self.address else self.address
        request.url = parts._replace(netloc=f"{ip}:{parts.port}" if parts.port else ip).geturl()
        return super().send(request, **kwargs)


def _post(url: str, host: str, address: str) -> requests.Response:
    with requests.Session() as session:
        session.mount("https://", _Pinned(host, address))
        return session.post(url, data={"List-Unsubscribe": "One-Click"}, timeout=TIMEOUT, allow_redirects=False,
                            headers={"User-Agent": f"Sortroom/{__version__}"})


def one_click(url: str) -> int:
    """Send the unsubscribe request; returns the HTTP status. Raises UnsubscribeError."""
    parts = urlsplit(url)
    if parts.scheme.lower() != "https" or not parts.hostname:
        raise UnsubscribeError(_("One-click unsubscribe needs an https link."))
    addresses = _public(parts.hostname, parts.port or 443)
    error: requests.RequestException | None = None
    for address in addresses:  # the checked ones, in the resolver's order, until one connects
        try:
            r = _post(url, parts.hostname, address)
            break
        except requests.ConnectionError as e:
            error = e
        except requests.RequestException as e:
            raise UnsubscribeError(_("Could not reach %(host)s: %(error)s", host=parts.hostname, error=e)) from None
    else:
        raise UnsubscribeError(_("Could not reach %(host)s: %(error)s", host=parts.hostname, error=error)) from None
    log.info("one-click unsubscribe at %s: HTTP %s", parts.hostname, r.status_code)
    if r.status_code >= 400:
        raise UnsubscribeError(_("%(host)s answered with error %(status)s.", host=parts.hostname,
                                 status=r.status_code))
    return r.status_code
