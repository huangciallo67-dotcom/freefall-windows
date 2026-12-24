"""Read the local IPv4 inventory without DNS lookups or a shell subprocess."""
import ctypes as c
from dataclasses import dataclass
import socket


@dataclass(frozen=True)
class LanAdapter:
    ipv4: str
    name: str = ""
    description: str = ""
    up: bool = True
    hardware: bool | None = None
    if_type: int = 0
    gateway: bool = False
    metric: int | None = None
    if_index: int = 0


u32, u64, ptr = c.c_uint32, c.c_uint64, c.c_void_p

# Windows SDK iptypes.h. Read only the prefixes needed here, keeping
# the socket address pointer aligned on both Win32 and Win64.

class _SocketAddress(c.Structure):
    _fields_ = [("pointer", ptr), ("size", c.c_int)]


class _Unicast(c.Structure):
    pass

_Unicast._fields_ = [
    ("length", u32), ("flags", u32), ("next", c.POINTER(_Unicast)),
    ("address", _SocketAddress),
    ("prefix_origin", u32), ("suffix_origin", u32), ("dad_state", u32),
]


class _Adapter(c.Structure):
    pass

_Adapter._fields_ = [
    ("length", u32), ("index", u32), ("next", c.POINTER(_Adapter)),
    ("id", ptr), ("unicast", c.POINTER(_Unicast)), ("anycast", ptr),
    ("multicast", ptr), ("dns", ptr), ("suffix", ptr),
    ("description", c.c_wchar_p), ("name", c.c_wchar_p),
    ("mac", c.c_ubyte * 8), ("mac_length", u32), ("flags", u32),
    ("mtu", u32), ("if_type", u32), ("status", u32), ("ipv6_index", u32),
    ("zones", u32 * 16), ("prefix", ptr), ("tx", u64), ("rx", u64),
    ("wins", ptr), ("gateway", ptr), ("metric", u32), ("metric6", u32),
]

# netioapi.h MIB_IF_ROW2. GetIfEntry2 writes the complete row, including
# the two link speeds and all 18 counters after ConnectionType.

class _IfRow(c.Structure):
    _fields_ = [
        ("luid", u64), ("index", u32), ("guid", u32 * 4),
        ("alias", c.c_wchar * 257), ("description", c.c_wchar * 257),
        ("mac_length", u32), ("mac", c.c_ubyte * 32), ("permanent_mac", c.c_ubyte * 32),
        ("mtu", u32), ("if_type", u32), ("tunnel", u32), ("media", u32),
        ("physical_medium", u32), ("access", u32), ("direction", u32),
        ("status_flags", c.c_ubyte), ("oper", u32), ("admin", u32),
        ("state", u32), ("network_guid", u32 * 4), ("connection", u32),
        ("speeds_and_counters", u64 * 20),
    ]


def windows_adapters() -> list[LanAdapter]:
    """GetAdaptersAddresses(AF_INET) plus the hardware flag from GetIfEntry2."""
    api = c.WinDLL("iphlpapi.dll")
    get_addresses = api.GetAdaptersAddresses
    get_addresses.argtypes = [u32, u32, ptr, ptr, c.POINTER(u32)]
    get_addresses.restype = u32
    get_row = api.GetIfEntry2
    get_row.argtypes = [c.POINTER(_IfRow)]
    get_row.restype = u32

    size = u32(15 * 1024)
    flags = 0x80 | 0x02 | 0x04 | 0x08  # Include gateways, skip anycast, multicast and DNS.
    for _ in range(3):
        buffer = c.create_string_buffer(size.value)
        rc = get_addresses(socket.AF_INET, flags, None, buffer, c.byref(size))
        if rc != 111:  # ERROR_BUFFER_OVERFLOW during an interface change
            break
    if rc == 232:  # ERROR_NO_DATA
        return []
    if rc:
        raise c.WinError(rc)

    found = []
    adapter = c.cast(buffer, c.POINTER(_Adapter))
    while adapter:
        entry = adapter.contents
        adapter = entry.next
        if entry.length < c.sizeof(_Adapter):
            continue
        row = _IfRow(index=entry.index)
        hardware = None
        up = entry.status == 1
        if entry.index and get_row(c.byref(row)) == 0:
            hardware = bool(row.status_flags & 1) and not (row.status_flags & 2 or row.tunnel)
            up = up and row.oper == 1 and row.admin == 1 and row.state != 2
        addr = entry.unicast
        while addr:
            item = addr.contents
            addr = item.next
            # Skip tentative, duplicated, deprecated and invalid addresses.
            if (item.length < c.sizeof(_Unicast) or item.dad_state != 4
                    or not item.address.pointer or item.address.size < 16):
                continue
            sockaddr = c.string_at(item.address.pointer, 16)
            if int.from_bytes(sockaddr[:2], "little") != socket.AF_INET:
                continue
            found.append(LanAdapter(
                socket.inet_ntoa(sockaddr[4:8]), entry.name or "", entry.description or "",
                up=up, hardware=hardware, if_type=entry.if_type, if_index=entry.index,
                gateway=bool(entry.gateway), metric=entry.metric,
            ))
    return found
