"""Read the names and expiry from the server certificate (standard library only).

Clients check the host name they used (e.g. tiles.local) against the
certificate's subjectAltName list. A missing name is the usual reason a
server works by IP address but not by its .local name, so the dashboard
shows the list and warns when the current host name is not in it.

A minimal DER walker is used because the stdlib has no public X.509 parser.
"""

from __future__ import annotations

import hashlib
import ipaddress
import os
import ssl
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, Iterator, List, Optional, Tuple

_SAN_OID = bytes([0x55, 0x1D, 0x11])  # 2.5.29.17


@dataclass
class CertInfo:
    sha256: str
    dns_names: List[str] = field(default_factory=list)
    ip_addresses: List[str] = field(default_factory=list)
    not_after: Optional[datetime] = None

    @property
    def names(self) -> List[str]:
        return self.dns_names + self.ip_addresses

    @property
    def expired(self) -> bool:
        return self.not_after is not None and self.not_after < datetime.now(timezone.utc)

    @property
    def days_left(self) -> Optional[int]:
        if self.not_after is None:
            return None
        return (self.not_after - datetime.now(timezone.utc)).days

    def covers(self, host: str) -> bool:
        """True if a client connecting to `host` would accept this certificate's names."""
        host = host.strip().rstrip(".").lower()
        if host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
        try:
            wanted_ip = ipaddress.ip_address(host)
        except ValueError:
            wanted_ip = None
        if wanted_ip is not None:
            if isinstance(wanted_ip, ipaddress.IPv6Address) and wanted_ip.ipv4_mapped:
                wanted_ip = wanted_ip.ipv4_mapped
            return any(ipaddress.ip_address(ip) == wanted_ip for ip in self.ip_addresses)
        for name in self.dns_names:
            name = name.lower().rstrip(".")
            if name == host:
                return True
            if name.startswith("*.") and "." in host and host.split(".", 1)[1] == name[2:]:
                return True
        return False


def san_entry(host: str) -> str:
    """The subjectAltName entry that would cover `host`, e.g. DNS:tiles.local or IP:192.168.1.50."""
    bare = host.strip().strip("[]")
    try:
        return "IP:" + str(ipaddress.ip_address(bare))
    except ValueError:
        return "DNS:" + bare.rstrip(".").lower()


def split_host(host_header: str) -> str:
    """Host header value -> host name/IP without the port."""
    value = host_header.strip()
    if value.startswith("["):
        return value[: value.find("]") + 1] if "]" in value else value
    if value.count(":") == 1:
        return value.split(":", 1)[0]
    return value


def _tlv(buf: bytes, pos: int) -> Tuple[int, int, int]:
    if pos + 2 > len(buf):
        raise ValueError("truncated DER")
    tag = buf[pos]
    length = buf[pos + 1]
    pos += 2
    if length & 0x80:
        count = length & 0x7F
        if count == 0 or count > 4 or pos + count > len(buf):
            raise ValueError("bad DER length")
        length = int.from_bytes(buf[pos:pos + count], "big")
        pos += count
    end = pos + length
    if end > len(buf):
        raise ValueError("truncated DER")
    return tag, pos, end


def _children(buf: bytes, start: int, end: int) -> Iterator[Tuple[int, int, int]]:
    pos = start
    while pos < end:
        tag, s, e = _tlv(buf, pos)
        yield tag, s, e
        pos = e


def _parse_time(tag: int, raw: bytes) -> Optional[datetime]:
    text = raw.decode("ascii", "replace")
    try:
        if tag == 0x17:  # UTCTime YYMMDDHHMMSSZ
            dt = datetime.strptime(text, "%y%m%d%H%M%SZ")
        elif tag == 0x18:  # GeneralizedTime YYYYMMDDHHMMSSZ
            dt = datetime.strptime(text, "%Y%m%d%H%M%SZ")
        else:
            return None
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc)


def parse_der(der: bytes) -> CertInfo:
    digest = hashlib.sha256(der).hexdigest().upper()
    info = CertInfo(sha256=":".join(digest[i:i + 2] for i in range(0, len(digest), 2)))
    _, cert_s, cert_e = _tlv(der, 0)
    tbs_tag, tbs_s, tbs_e = next(_children(der, cert_s, cert_e))
    fields = list(_children(der, tbs_s, tbs_e))
    i = 1 if fields and fields[0][0] == 0xA0 else 0  # optional version [0]
    # serial, signature algorithm, issuer, validity, subject, public key, [extensions]
    validity = fields[i + 3]
    times = list(_children(der, validity[1], validity[2]))
    if len(times) == 2:
        info.not_after = _parse_time(times[1][0], der[times[1][1]:times[1][2]])
    for tag, s, e in fields[i + 6:]:
        if tag != 0xA3:
            continue
        _, seq_s, seq_e = _tlv(der, s)
        for _, ext_s, ext_e in _children(der, seq_s, seq_e):
            parts = list(_children(der, ext_s, ext_e))
            if not parts or parts[0][0] != 0x06 or der[parts[0][1]:parts[0][2]] != _SAN_OID:
                continue
            octet = parts[-1]
            _, names_s, names_e = _tlv(der, octet[1])
            for ntag, ns, ne in _children(der, names_s, names_e):
                value = der[ns:ne]
                if ntag == 0x82:  # dNSName
                    info.dns_names.append(value.decode("ascii", "replace"))
                elif ntag == 0x87 and len(value) in (4, 16):  # iPAddress
                    info.ip_addresses.append(str(ipaddress.ip_address(value)))
    return info


_cache: Dict[str, Tuple[Tuple[int, int], Optional[CertInfo]]] = {}


def load(path: str) -> Optional[CertInfo]:
    """Parse the first certificate in a PEM file; None if missing or unreadable."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (st.st_mtime_ns, st.st_size)
    cached = _cache.get(path)
    if cached and cached[0] == key:
        return cached[1]
    try:
        with open(path, "r", encoding="ascii") as f:
            pem = f.read()
        begin = pem.index("-----BEGIN CERTIFICATE-----")
        end = pem.index("-----END CERTIFICATE-----", begin) + len("-----END CERTIFICATE-----")
        info: Optional[CertInfo] = parse_der(ssl.PEM_cert_to_DER_cert(pem[begin:end]))
    except (OSError, ValueError, StopIteration, IndexError):
        info = None
    _cache[path] = (key, info)
    return info
