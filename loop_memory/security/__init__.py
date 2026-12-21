"""Security helpers: secret storage, transport guard, host guard.

``secrets.py`` holds the cross-platform secret store; ``transport.py``
holds the client-side transport guard added in 0.4.21 (see that module
for the full rationale); ``hostguard.py`` holds the **server-side** DNS
rebinding guard added in 0.4.24; ``redaction.py`` holds the path and
query redaction added in 0.4.27.
"""
from .hostguard import (
    host_is_allowed,
    looks_like_browser_fetch,
    machine_host_names,
    split_host_port,
)
from .transport import (
    InsecureTransportError,
    TransportVerdict,
    assert_secure_transport,
    classify_url,
    install_safe_redirect_handler,
    is_loopback_host,
)
from .redaction import (
    redact_home,
    redact_query,
)
from .secrets import (
    account_for,
    backend_display_name,
    backend_name,
    delete_secret,
    get_secret,
    has_secret,
    set_secret,
)

__all__ = [
    "InsecureTransportError",
    "redact_home",
    "redact_query",
    "TransportVerdict",
    "host_is_allowed",
    "looks_like_browser_fetch",
    "machine_host_names",
    "split_host_port",
    "assert_secure_transport",
    "classify_url",
    "install_safe_redirect_handler",
    "is_loopback_host",
    "account_for",
    "backend_display_name",
    "backend_name",
    "delete_secret",
    "get_secret",
    "has_secret",
    "set_secret",
]
