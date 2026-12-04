"""Self-signed TLS certificate generation and fingerprinting."""

from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import socket
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


def get_local_ipv4_addresses() -> list[str]:
    """Find all valid local IPv4 addresses on this host."""
    addresses = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.5)
        try:
            s.connect(("8.8.8.8", 80))
            addresses.add(s.getsockname()[0])
        finally:
            s.close()
    except Exception:
        pass

    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = str(info[4][0])
            if not ip.startswith("127."):
                addresses.add(ip)
    except Exception:
        pass

    if not addresses:
        addresses.add("127.0.0.1")

    return list(sorted(addresses))


_VIRTUAL_ADAPTER_TOKENS = (
    "vethernet",
    "hyper-v",
    "wsl",
    "vmware",
    "virtualbox",
    "vbox",
    "docker",
    "tailscale",
    "zerotier",
    "wireguard",
    "wintun",
    "tap-",
    "tun",
    "vpn",
    "loopback",
    "bluetooth",
    "teredo",
    "isatap",
    "npcap",
)
_IPV4_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")


def _default_outbound_ipv4() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.25)
            s.connect(("8.8.8.8", 80))
            return str(s.getsockname()[0])
    except Exception:
        return None


def _parse_windows_ipconfig(raw: str) -> list[dict[str, Any]]:
    """Parse Windows `ipconfig` output into adapter interface records."""
    records: list[dict[str, Any]] = []
    current_name = ""
    current_ips: list[str] = []
    has_gateway = False

    def _flush() -> None:
        if not current_name or not current_ips:
            return
        lower = current_name.lower()
        is_virtual = any(tok in lower for tok in _VIRTUAL_ADAPTER_TOKENS)
        for ip in current_ips:
            try:
                addr = ipaddress.IPv4Address(ip)
            except ValueError:
                continue
            if addr.is_loopback:
                continue
            is_link_local = addr.is_link_local
            if is_virtual:
                kind = "virtual"
            elif "wi-fi" in lower or "wifi" in lower or "wireless" in lower or "wlan" in lower:
                kind = "wifi"
            elif "ethernet" in lower:
                kind = "ethernet"
            elif is_link_local:
                kind = "link_local"
            else:
                kind = "lan"
            records.append(
                {
                    "ip": ip,
                    "adapter": current_name,
                    "kind": kind,
                    "is_virtual": is_virtual or is_link_local,
                    "has_gateway": has_gateway,
                    "is_private": bool(addr.is_private),
                }
            )

    for raw_line in raw.splitlines():
        if not raw_line.strip():
            continue
        if not raw_line[0].isspace() and raw_line.rstrip().endswith(":"):
            _flush()
            current_name = raw_line.strip().rstrip(":")
            # Trim generic prefixes for concise UI display while keeping full meaning
            for prefix in ("Ethernet adapter ", "Wireless LAN adapter ", "Unknown adapter "):
                if current_name.startswith(prefix):
                    current_name = current_name[len(prefix):]
                    break
            current_ips = []
            has_gateway = False
            continue
        if not current_name or ":" not in raw_line:
            continue
        key, _, val = raw_line.partition(":")
        key_l = key.lower()
        if "ipv4" in key_l or "ip address" in key_l:
            m = _IPV4_RE.search(val)
            if m and m.group(1) not in current_ips:
                current_ips.append(m.group(1))
        elif "default gateway" in key_l:
            if _IPV4_RE.search(val):
                has_gateway = True

    _flush()
    return records


def get_network_interfaces() -> list[dict[str, Any]]:
    """Return classified IPv4 interfaces on this host for LAN/QR pairing selection."""
    primary_ip = _default_outbound_ipv4()
    by_ip: dict[str, dict[str, Any]] = {}

    if sys.platform == "win32":
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.run(
                ["ipconfig"],
                capture_output=True,
                text=True,
                timeout=3,
                creationflags=creationflags,
            )
            if proc.returncode == 0 and proc.stdout:
                for rec in _parse_windows_ipconfig(proc.stdout):
                    by_ip[rec["ip"]] = rec
        except Exception:
            pass

    for ip in get_local_ipv4_addresses():
        if ip.startswith("127."):
            continue
        if ip not in by_ip:
            try:
                addr = ipaddress.IPv4Address(ip)
                is_link_local = bool(addr.is_link_local)
                is_private = bool(addr.is_private)
            except ValueError:
                is_link_local = False
                is_private = False
            by_ip[ip] = {
                "ip": ip,
                "adapter": "Network Interface",
                "kind": "link_local" if is_link_local else "lan",
                "is_virtual": is_link_local,
                "has_gateway": ip == primary_ip,
                "is_private": is_private,
            }

    interfaces = list(by_ip.values())
    for item in interfaces:
        item["is_primary"] = item["ip"] == primary_ip
        kind_label = {
            "wifi": "Wi-Fi",
            "ethernet": "Ethernet",
            "lan": "LAN",
            "virtual": "Virtual/VPN",
            "link_local": "Link-Local",
        }.get(str(item["kind"]), "LAN")
        item["label"] = f"{item['ip']} ({item['adapter']} · {kind_label})"

    kind_priority = {"wifi": 0, "ethernet": 1, "lan": 2, "link_local": 3, "virtual": 4}
    interfaces.sort(
        key=lambda x: (
            1 if x["is_virtual"] else 0,
            0 if x["is_primary"] else 1,
            0 if x["has_gateway"] else 1,
            0 if x["is_private"] else 1,
            kind_priority.get(str(x["kind"]), 5),
            str(x["ip"]),
        )
    )
    return interfaces


def select_preferred_lan_ip(preferred_ip: str | None = None) -> tuple[str, list[dict[str, Any]]]:
    """Select the best non-virtual LAN IPv4 address (or honor an explicit valid choice)."""
    interfaces = get_network_interfaces()
    if preferred_ip:
        for item in interfaces:
            if item["ip"] == preferred_ip:
                return preferred_ip, interfaces
        try:
            addr = ipaddress.IPv4Address(preferred_ip)
            if not addr.is_loopback:
                return preferred_ip, interfaces
        except ValueError:
            pass
    if interfaces:
        return str(interfaces[0]["ip"]), interfaces
    fallback = get_local_ipv4_addresses()
    return (fallback[0] if fallback else "127.0.0.1"), interfaces


def generate_self_signed_cert(
    cert_path: Path,
    key_path: Path,
    hostname: str = "piphotos.local",
    extra_ips: Sequence[str] | None = None,
    validity_days: int = 3650,
) -> str:
    """Generate a self-signed EC certificate and return its SHA-256 fingerprint.

    Uses ECDSA P-256 for small key/cert size and fast handshakes
    (important on Pi Zero 2 W).
    Includes the server's LAN IP and hostname in the Subject Alternative Name (SAN).
    Writes key.pem with mode 0600 and the certs directory with 0700.
    """
    key = ec.generate_private_key(ec.SECP256R1())

    subject = issuer = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, hostname),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "PiPhotos"),
    ])

    # Build SAN entries
    san_entries: list[x509.GeneralName] = [
        x509.DNSName(hostname),
        x509.DNSName("localhost"),
    ]

    sys_hostname = socket.gethostname()
    if sys_hostname and sys_hostname != hostname:
        san_entries.append(x509.DNSName(sys_hostname))

    san_entries.append(x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")))

    # Collect and add all local LAN IPs
    all_ips = set(get_local_ipv4_addresses())
    if extra_ips:
        all_ips.update(extra_ips)

    for ip_str in sorted(all_ips):
        try:
            san_entries.append(x509.IPAddress(ipaddress.ip_address(ip_str)))
        except ValueError:
            pass

    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=validity_days))
        .add_extension(
            x509.SubjectAlternativeName(san_entries),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )

    cert_dir = cert_path.parent
    cert_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(cert_dir, 0o700)
    except OSError:
        pass

    key_bytes = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )

    # Write key with 0600 mode
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(key_path), flags, 0o600)
    with open(fd, "wb") as f:
        f.write(key_bytes)
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass

    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))

    return get_cert_fingerprint(cert_path)


def get_cert_fingerprint(cert_path: Path) -> str:
    """Return the SHA-256 fingerprint of a PEM certificate, colon-separated."""
    cert_pem = cert_path.read_bytes()
    cert = x509.load_pem_x509_certificate(cert_pem)
    digest = cert.fingerprint(hashes.SHA256())
    return ":".join(f"{b:02X}" for b in digest)
