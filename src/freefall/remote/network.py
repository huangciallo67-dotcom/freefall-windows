import ipaddress
import json
import os
import socket
import ssl
import subprocess
from dataclasses import dataclass
from typing import Literal

HostKind = Literal["loopback", "rfc1918", "tailscale", "wildcard", "public", "invalid"]
_PRIVATE = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
_CGNAT = ipaddress.ip_network("100.64.0.0/10")


@dataclass(frozen=True)
class NetworkProbeResult:
    available: bool = False
    ipv4: str = ""
    is_derp_relayed: bool = False
    message: str = "Tailscale unavailable"


@dataclass(frozen=True)
class BindPolicyResult:
    host: str
    port: int
    tls_enabled: bool
    transport_mode: str
    is_derp_relayed: bool = False

    @property
    def origin(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{'https' if self.tls_enabled else 'http'}://{host}:{self.port}"


def classify_bind_host(host: str) -> HostKind:
    if not isinstance(host, str) or "%" in host:
        return "invalid"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "invalid"
    if ip.is_unspecified:
        return "wildcard"
    if ip.is_loopback:
        return "loopback"
    if ip in _CGNAT:
        return "tailscale"
    if any(ip in net for net in _PRIVATE):
        return "rfc1918"
    return "public"


def validate_tls_pair(cert_path: str, key_path: str) -> None:
    if not cert_path or not key_path:
        raise ValueError("both certificate and key required")
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert_path, key_path, password="")
    except (OSError, ValueError, TypeError):
        raise ValueError("invalid TLS certificate/key") from None


def _local_ipv4(ip):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind((ip, 0))
        return True
    except OSError:
        return False


def probe_tailscale(timeout_s: float = 1.0) -> NetworkProbeResult:
    try:
        result = subprocess.run(
            ["tailscale", "status", "--json"], shell=False, capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            timeout=min(timeout_s, 1.0), check=True,
        )
        status = json.loads(result.stdout)
        if status["BackendState"] == "Running":
            node = status["Self"]
            for ip in node["TailscaleIPs"]:
                if classify_bind_host(ip) == "tailscale" and _local_ipv4(ip):
                    relay = bool(node.get("Relay") and not node.get("CurAddr"))
                    note = "经 Tailscale DERP 中继（推测）" if relay else "Tailscale 路径未确认"
                    return NetworkProbeResult(True, ip, relay, note + "，不代表应用层 TLS")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError,
            AttributeError, RecursionError, OverflowError):
        pass
    return NetworkProbeResult()


def validate_bind_policy(host: str, port: int, *, cert_path: str = "", key_path: str = "",
                         allow_insecure_lan: bool = False) -> BindPolicyResult:
    kind = classify_bind_host(host)
    if kind in {"invalid", "wildcard", "public"}:
        raise ValueError("unsupported bind address")
    if type(port) is not int or (port != 0 and not 1024 <= port <= 65535):
        raise ValueError("invalid port")
    tls = bool(cert_path or key_path)
    if tls:
        validate_tls_pair(cert_path, key_path)
    elif kind != "loopback" and allow_insecure_lan is not True:
        raise ValueError("TLS or explicit LAN opt-in required")
    relay = False
    if kind == "tailscale":
        probe = probe_tailscale()
        if not probe.available or probe.ipv4 != host:
            raise ValueError("unverified Tailscale address")
        relay = probe.is_derp_relayed
    mode = "lan" if kind == "rfc1918" else kind
    if tls:
        mode += "_tls"
    elif kind != "loopback":
        mode += "_insecure"
    return BindPolicyResult(str(ipaddress.ip_address(host)), port, tls, mode, relay)
