"""Strict configuration validation for direct, trusted-LAN management."""
from __future__ import annotations

import re
from ipaddress import ip_network
from urllib.parse import urlsplit

from .peer_networks import normalize_trusted_peers, parse_peer_network

# Explicit ranges avoid accepting public or excessively broad networks.
_PRIVATE = tuple(map(ip_network, (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8",
    "169.254.0.0/16", "fc00::/7", "fe80::/10", "::1/128",
)))


def normalize_management_networks(value: str | list[str]) -> list[str]:
    peers = normalize_trusted_peers(value)
    for peer in peers:
        network = parse_peer_network(peer)
        if not any(network.version == private.version and network.subnet_of(private) for private in _PRIVATE):
            raise ValueError("web.management_trusted_clients must contain only private or loopback networks")
    return peers


def normalize_management_hosts(value: str | list[str]) -> list[str]:
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError("web.management_allowed_hosts must be a list of exact hosts")
    hosts = []
    for item in value:
        host = item.strip().lower()
        if not host:
            continue
        try:
            parsed = urlsplit("//" + host)
            port = parsed.port
            if (not parsed.hostname or parsed.username is not None or parsed.password is not None
                or parsed.path or parsed.query or parsed.fragment or not re.fullmatch(r"[a-z0-9.:[\]-]+", host)
                or (port is not None and not 1 <= port <= 65535)):
                raise ValueError
            name = parsed.hostname
            if ":" in name:
                from ipaddress import IPv6Address
                IPv6Address(name)
            elif not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                         for label in name.split(".")):
                raise ValueError
            if host.endswith(":") or "*" in host:
                raise ValueError
        except ValueError as exc:
            raise ValueError("web.management_allowed_hosts requires exact host[:port] authorities") from exc
        hosts.append(host)
    return list(dict.fromkeys(hosts))
