"""Canonical, credential-free endpoints shared by model settings and discovery."""

import ipaddress
import re
from urllib.parse import urlsplit, urlunsplit

from app.core.config import MODEL_PROTOCOLS


_DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\Z", re.ASCII)
_ROUTES = {"openai_chat": "/chat/completions", "openai_responses": "/responses", "anthropic_messages": "/messages"}


def normalize_model_endpoint(value, protocol="openai_chat"):
    """Accept a base or supported full route; HTTPS is required off loopback."""
    if not isinstance(protocol, str) or protocol not in MODEL_PROTOCOLS:
        raise ValueError("invalid_model_protocol")
    if not isinstance(value, str) or not 1 <= len(value) <= 2048 or any(ord(c) < 33 or ord(c) > 126 for c in value) or any(c in value for c in "\\%?#"):
        raise ValueError("invalid_model_endpoint")
    parsed = urlsplit(value)
    host, port = parsed.hostname, parsed.port
    if parsed.scheme not in {"http", "https"} or not host or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment or parsed.netloc.endswith(":") or (port is not None and not 1 <= port <= 65535):
        raise ValueError("invalid_model_endpoint")
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority += f":{port}"
    if parsed.netloc.lower() != authority.lower():
        raise ValueError("invalid_model_endpoint")
    if (parsed.scheme == "https" and port == 443) or (parsed.scheme == "http" and port == 80):
        authority = f"[{host}]" if ":" in host else host
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if len(host) > 253 or not all(_DNS_LABEL.fullmatch(label) for label in host.split(".")):
            raise ValueError("invalid_model_endpoint") from None
        loopback = host.lower() == "localhost"
    else:
        loopback = address.is_loopback
    if parsed.scheme == "http" and not loopback:
        raise ValueError("invalid_model_endpoint")
    path = parsed.path
    if (path and not re.fullmatch(r"/[A-Za-z0-9._~!$&'()*+,;=:@/-]*", path, re.ASCII)) or "//" in path or any(part in {".", ".."} for part in path.split("/")):
        raise ValueError("invalid_model_endpoint")
    path = path.rstrip("/")
    gemini_route = re.search(r"/models/[^/]+:(?:streamGenerateContent|generateContent)\Z", path)
    if gemini_route:
        path = path[:gemini_route.start()]
    else:
        for route in _ROUTES.values():
            if path.endswith(route):
                path = path[:-len(route)]
                break
    path += _ROUTES.get(protocol, "")
    return urlunsplit((parsed.scheme.lower(), authority.lower(), path, "", ""))


def model_list_endpoint(value, protocol):
    endpoint = normalize_model_endpoint(value, protocol)
    route = _ROUTES.get(protocol, "")
    return (endpoint[:-len(route)] if route else endpoint) + "/models"
