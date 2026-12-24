import ipaddress
import json
import os
import re
import socket
import ssl
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from ._interfaces import LanAdapter, windows_adapters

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


# Proxy/TUN and virtual-adapter ranges that must never win LAN detection:
# 198.18.0.0/15 is the benchmarking range most proxy TUNs squat on,
# 100.64.0.0/10 is CGNAT (Tailscale/proxy), 169.254.0.0/16 link-local.
_EXCLUDED_LAN = tuple(map(ipaddress.ip_network, (
    "198.18.0.0/15", "100.64.0.0/10", "169.254.0.0/16",
    "127.0.0.0/8", "0.0.0.0/8", "224.0.0.0/4", "240.0.0.0/4",
)))
# Host-only and hotspot subnets are suggestions for manual entry only.
_VIRTUAL_LAN = tuple(map(ipaddress.ip_network, (
    "192.168.56.0/24",   # VirtualBox host-only
    "192.168.137.0/24",  # Windows ICS / hotspot
    "192.168.99.0/24",   # Docker Toolbox
    "172.17.0.0/16",     # Docker bridge
)))


@dataclass(frozen=True)
class LanDetectResult:
    ipv4: str = ""
    message: str = ""
    alternatives: tuple[str, ...] = ()
    manual_only: bool = False


@dataclass(frozen=True, order=True)
class _LanChoice:
    manual_only: bool
    suspect_subnet: bool
    off_route: bool
    no_gateway: bool
    metric: int
    address: ipaddress.IPv4Address
    name: str = field(compare=False)

    def describe(self) -> str:
        return f"{self.address} ({self.name})" if self.name else str(self.address)


_VIRTUAL_NAME = re.compile(
    r"wsl|hyper[- ]?v|vethernet|docker|vmware|vmnet|virtual|vbox|host[- ]?only|"
    r"vpn|tailscale|wireguard|wintun|zerotier|hamachi|loopback|tunnel|"
    r"anyconnect|fortinet|openconnect|clash|sing[- ]?box|虚拟|隧道|回环|"
    r"(?<![a-z])(?:tap|tun|wg|ppp)(?![a-z])", re.I,
)


def _virtual(adapter: LanAdapter) -> bool:
    return (adapter.hardware is False
            or adapter.if_type in {23, 24, 53, 131}  # PPP, loopback, proprietary virtual, tunnel
            or bool(_VIRTUAL_NAME.search(f"{adapter.name} {adapter.description}")))


def _enumerate_ipv4_candidates() -> list[LanAdapter]:
    if os.name == "nt":
        return windows_adapters()
    # Non-Windows callers may still suggest a local IP for manual entry.
    return [LanAdapter(info[4][0]) for info in
            socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]


def _route_source_ipv4() -> str:
    """Ask the OS for a route hint without transmitting any packets."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
    except OSError:
        return ""


def detect_lan_ipv4(candidates: list[LanAdapter | str] | None = None,
                    route_ip: str | None = None) -> LanDetectResult:
    """Suggest a bindable local IP. A route can rank but never add an address."""
    if candidates is None:
        try:
            candidates = _enumerate_ipv4_candidates()
        except (OSError, AttributeError):
            return LanDetectResult(message="无法读取网卡信息，请手动填写本机局域网 IPv4")
    if route_ip is None:
        route_ip = _route_source_ipv4()

    rows = [LanAdapter(c) if isinstance(c, str) else c for c in candidates
            if isinstance(c, (str, LanAdapter))]
    # A bind by IP cannot select between interfaces sharing the same address.
    blocked = {a.ipv4 for a in rows if a.up and _virtual(a)}
    owners = {}
    for adapter in rows:
        if adapter.up and adapter.if_index:
            previous = owners.setdefault(adapter.ipv4, adapter.if_index)
            if previous != adapter.if_index:
                blocked.add(adapter.ipv4)
    ranked: dict[str, _LanChoice] = {}
    bindable: dict[str, bool] = {}
    for row in rows:
        if not row.up or row.ipv4 in blocked:
            continue
        try:
            ip = ipaddress.IPv4Address(row.ipv4)
        except ValueError:
            continue
        if any(ip in net for net in _EXCLUDED_LAN) or not any(ip in net for net in _PRIVATE):
            continue
        address = str(ip)
        if address not in bindable:
            bindable[address] = _local_ipv4(address)
        if not bindable[address]:
            continue
        # Separate tiers: no route bonus can promote a host-only subnet
        # over an ordinary LAN. Never compare dotted decimal strings.
        suspect = any(ip in net for net in _VIRTUAL_LAN)
        choice = _LanChoice(
            manual_only=suspect or row.hardware is not True, suspect_subnet=suspect,
            off_route=address != route_ip, no_gateway=not row.gateway,
            metric=row.metric if row.metric is not None else 2**32, address=ip, name=row.name,
        )
        if address not in ranked or choice < ranked[address]:
            ranked[address] = choice

    if not ranked:
        return LanDetectResult(message="未探测到可用的局域网 IPv4，已排除代理、虚拟或不可绑定的网卡。"
                                       "请手动填写本机局域网 IP 后重试")
    ordered = sorted(ranked.values())
    best = ordered[0]
    if best.manual_only:
        suggestions = tuple(str(item.address) for item in ordered)
        return LanDetectResult(str(best.address), f"仅有未核实或疑似虚拟网段的地址 {'、'.join(suggestions)}，"
                               "请核对网卡并手动填写本机 IP", suggestions[1:], manual_only=True)
    alternatives = [item for item in ordered[1:] if not item.manual_only]
    message = f"已自动探测局域网地址 {best.describe()}"
    if alternatives:
        message += "。其他可用地址 " + "、".join(item.describe() for item in alternatives)
    return LanDetectResult(str(best.address), message, tuple(str(item.address) for item in alternatives))


def resolve_lan_host(host: str, *, confirm: Callable[[str], bool] | None = None) -> tuple[str, str]:
    """Return (host, note). Callers still enforce bind policy and TLS consent."""
    host = (host or "").strip()
    if host:
        return host, ""
    result = detect_lan_ipv4()
    if not result.ipv4 or result.manual_only:
        raise ValueError(result.message)
    if result.alternatives and (confirm is None or not confirm(result.message)):
        raise ValueError(result.message + "。请手动填写所需 IP，命令行用 --remote-bind IP")
    return result.ipv4, result.message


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
