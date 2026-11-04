"""Which addresses are worth probing at all.

Discovery could always probe an address you gave it; it could never work out what
addresses exist. ``scan_hosts`` defaulted to ``["127.0.0.1"]``, so "scan the network"
scanned this machine.

The cheap answer is already in the kernel. Anything this box has exchanged a packet with
recently is in the neighbour table, with its MAC address, because that is what ARP is
for. On this network that is 26 entries against a /24's 254 -- and unlike a blind sweep
every one of them is known to exist. Probing those 26 across ten ports took 0.37s
measured; the full sweep is available but is not the default.

**The reference implementation this replaces gets four things wrong, and they compound.**
`model-chat-cli`'s scanner opens a UDP socket to 8.8.8.8, reads back the local address,
truncates it at three octets and scans `.1`-`.255`. So: the prefix length is assumed
rather than read, which finds a quarter of a /22 and wastes half a /25; the failure path
returns a hardcoded `192.168.1.1`, quietly scanning a subnet you are not on; only the
default-route interface is ever considered; and the neighbour table -- the one source
that costs nothing and cannot be wrong -- is not consulted.

Reading `ip -j` costs one 2ms subprocess and answers all four. It is not available
everywhere, so the UDP trick remains as a fallback, but an inferred interface is marked
``inferred`` and the caller says so out loud rather than sweeping a guess in silence.
"""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import subprocess
from dataclasses import dataclass

from ramp.util.log import get_logger

log = get_logger(__name__)

# A /22 is 1022 addresses, which is a few seconds of connect probes. Past that a sweep
# stops being a scan and starts being something a network notices, so it needs asking
# for. A /16 would be 65,534 probes nobody typed on purpose.
MAX_SWEEP_HOSTS = 1022

# `ip` answers in about two milliseconds. This bound is only here so a wedged binary
# cannot hang a scan.
_IP_TIMEOUT = 2.0

# Interfaces that exist because of container or VPN plumbing. Their neighbours are
# containers, and sweeping a docker bridge finds docker. Matched on name because that is
# what the kernel gives us and it is stable across distributions.
_VIRTUAL_PREFIXES = (
    "docker", "br-", "veth", "virbr", "vmnet", "tun", "tap", "wg", "zt", "tailscale",
    "utun", "awdl", "llw", "bridge",
)

# A neighbour in one of these states has an entry but no confirmed host behind it:
# FAILED means resolution was tried and nobody answered.
_DEAD_STATES = frozenset({"FAILED", "INCOMPLETE", "NONE"})


@dataclass(frozen=True, slots=True)
class Interface:
    """One IPv4 interface, as the kernel describes it."""

    name: str
    address: str
    prefixlen: int
    virtual: bool = False
    #: True when the prefix was assumed rather than read. Callers must say so.
    inferred: bool = False

    @property
    def network(self) -> ipaddress.IPv4Network:
        return ipaddress.IPv4Network(f"{self.address}/{self.prefixlen}", strict=False)

    @property
    def host_count(self) -> int:
        return max(self.network.num_addresses - 2, 0)


def _ip_json(*args: str) -> list[dict] | None:
    """Run ``ip -j -4 <args>`` and parse it, or None if that is not possible here."""
    try:
        completed = subprocess.run(
            ["ip", "-j", "-4", *args],
            capture_output=True,
            text=True,
            timeout=_IP_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("ip %s unavailable: %s", " ".join(args), exc)
        return None
    if completed.returncode != 0:
        log.debug("ip %s failed: %s", " ".join(args), completed.stderr.strip()[:200])
        return None
    try:
        parsed = json.loads(completed.stdout or "[]")
    except json.JSONDecodeError as exc:
        log.debug("ip %s returned unparseable json: %s", " ".join(args), exc)
        return None
    return parsed if isinstance(parsed, list) else None


def _is_virtual(name: str) -> bool:
    return name.startswith(_VIRTUAL_PREFIXES)


def _inferred_interface() -> Interface | None:
    """Last resort: ask the routing table which address talks to the outside world.

    Connecting a UDP socket sends nothing -- it only makes the kernel pick a source
    address -- so this is free and works with no network. The prefix is a guess, and the
    ``inferred`` flag exists so nobody mistakes it for a reading.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        address = sock.getsockname()[0]
    except OSError as exc:
        log.debug("could not infer a local address: %s", exc)
        return None
    finally:
        sock.close()
    if not address or address.startswith("127."):
        return None
    return Interface(name="?", address=address, prefixlen=24, inferred=True)


def _command_text(args: list[str]) -> str | None:
    """Run a probe command and return stdout, or None if it is missing or failed."""
    try:
        completed = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=_IP_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("%s unavailable: %s", args[0], exc)
        return None
    if completed.returncode != 0:
        log.debug("%s failed: %s", args[0], (completed.stderr or "").strip()[:200])
        return None
    return completed.stdout or ""


def _ifconfig_text() -> str | None:
    return _command_text(["ifconfig"])


def _arp_text() -> str | None:
    return _command_text(["arp", "-an"])


def _prefixlen_from_netmask(mask: str) -> int | None:
    """Hex (``0xffffff00``) or dotted (``255.255.255.0``) netmask to a prefix length."""
    try:
        packed = int(mask, 16) if mask.lower().startswith("0x") else int(ipaddress.IPv4Address(mask))
    except (ValueError, ipaddress.AddressValueError):
        return None
    if packed < 0 or packed > 0xFFFFFFFF:
        return None
    prefix = bin(packed).count("1")
    expected = (0xFFFFFFFF << (32 - prefix)) & 0xFFFFFFFF if prefix else 0
    if packed != expected:
        return None
    return prefix


def _interfaces_from_ifconfig(text: str, *, include_virtual: bool = False) -> list[Interface]:
    """Parse ``ifconfig`` (Linux or BSD). Prefix length comes from the netmask."""
    found: list[Interface] = []
    name = ""
    virtual = False
    for line in text.splitlines():
        header = line.split(":", 1)[0] if ":" in line[:32] and not line.startswith(("\t", " ")) else ""
        if header and line.startswith(header + ":"):
            name = header.strip()
            virtual = _is_virtual(name)
            continue
        if not name:
            continue
        match = re.search(
            r"inet\s+(\d+\.\d+\.\d+\.\d+)(?:\s+-->\s+\S+)?\s+netmask\s+(\S+)",
            line,
        )
        if match is None:
            continue
        address, mask = match.group(1), match.group(2)
        prefixlen = _prefixlen_from_netmask(mask)
        if prefixlen is None:
            continue
        try:
            ip = ipaddress.IPv4Address(address)
        except ValueError:
            continue
        if ip.is_loopback:
            continue
        if virtual and not include_virtual:
            continue
        found.append(Interface(name, address, prefixlen, virtual=virtual))
    return found


def _neighbours_from_arp(text: str) -> list[str]:
    """Parse ``arp -an``. Incomplete entries and virtual interfaces are skipped."""
    seen: list[str] = []
    for line in text.splitlines():
        match = re.search(
            r"\((\d+\.\d+\.\d+\.\d+)\) at ([0-9a-fA-F:]+) on (\S+)",
            line,
        )
        if match is None:
            continue
        dst, _mac, dev = match.group(1), match.group(2), match.group(3)
        if _is_virtual(dev) or dst in seen:
            continue
        try:
            ipaddress.IPv4Address(dst)
        except ValueError:
            continue
        seen.append(dst)
    return seen


def interfaces(*, include_virtual: bool = False) -> list[Interface]:
    """Every IPv4 interface with a real address, prefix length read from the kernel."""
    payload = _ip_json("addr", "show")
    if payload is not None:
        found: list[Interface] = []
        for link in payload:
            name = str(link.get("ifname") or "")
            if not name:
                continue
            virtual = _is_virtual(name)
            for info in link.get("addr_info") or []:
                if info.get("family") != "inet" or info.get("scope") == "host":
                    continue
                address, prefixlen = info.get("local"), info.get("prefixlen")
                if not address or not isinstance(prefixlen, int):
                    continue
                if virtual and not include_virtual:
                    continue
                found.append(Interface(name, str(address), prefixlen, virtual=virtual))
        return found

    parsed = _interfaces_from_ifconfig(_ifconfig_text() or "", include_virtual=include_virtual)
    if parsed:
        return parsed
    inferred = _inferred_interface()
    return [inferred] if inferred is not None else []


def neighbours() -> list[str]:
    """Hosts the kernel has seen on the wire, newest table order, deduplicated.

    This is the pre-scan. Every address here answered an ARP request at some point, so
    unlike a swept range there is no question of whether anything is there.
    """
    payload = _ip_json("neigh", "show")
    if payload is not None:
        seen: list[str] = []
        for entry in payload:
            dst = str(entry.get("dst") or "")
            if not dst or dst in seen:
                continue
            states = {str(s).upper() for s in entry.get("state") or []}
            # No link-layer address and no usable state means the entry is a question, not
            # an answer.
            if states & _DEAD_STATES or not entry.get("lladdr"):
                continue
            if _is_virtual(str(entry.get("dev") or "")):
                continue
            try:
                ipaddress.IPv4Address(dst)
            except ValueError:
                continue
            seen.append(dst)
        return seen

    return _neighbours_from_arp(_arp_text() or "")


class SweepTooWide(Exception):
    """The prefix covers more hosts than a scan should probe unasked."""


def sweep_range(interface: Interface, *, limit: int = MAX_SWEEP_HOSTS) -> list[str]:
    """Every usable address on ``interface``'s network.

    Raises ``SweepTooWide`` rather than quietly probing tens of thousands of addresses:
    a /16 on a lab interface is a real thing to be attached to and not a thing to sweep
    because a flag defaulted that way.
    """
    if interface.host_count > limit:
        raise SweepTooWide(
            f"{interface.name} is a /{interface.prefixlen} ({interface.host_count} hosts); "
            f"pass --force to sweep more than {limit}"
        )
    return [str(host) for host in interface.network.hosts()]


LOCAL_SUFFIXES = (".local", ".lan", ".home", ".internal", ".localdomain", ".home.arpa")


def is_local_address(url: str) -> bool:
    """Whether ``url`` points at something on this machine or this network.

    A private, loopback or link-local IP, or a name with no dots or a LAN suffix. The
    question matters because `waive scan` assigns roles to what it finds, and a hosted
    provider that is merely *configured* must never be found that way: its listing is
    hundreds of models, the largest window on the internet is always one of them, and
    a scan once made a free OpenRouter model `main` on a machine with four local boxes.
    """
    from urllib.parse import urlsplit

    host = urlsplit(url if "://" in url else f"http://{url}").hostname or ""
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        lowered = host.lower()
        return "." not in lowered or lowered.endswith(LOCAL_SUFFIXES)
    return ip.is_private or ip.is_loopback or ip.is_link_local


def seeds(*, deep: bool = False, force: bool = False) -> tuple[list[str], list[str]]:
    """Addresses worth probing, as ``(hosts, warnings)``.

    Shallow is the neighbour table plus loopback -- everything known to exist. Deep adds
    the full range of each non-virtual interface. Warnings are returned rather than
    logged so the CLI can put them in front of the operator, which is the whole point of
    distinguishing a read prefix from an inferred one.
    """
    warnings: list[str] = []
    hosts: list[str] = ["127.0.0.1", *neighbours()]

    if not deep:
        return _dedupe(hosts), warnings

    for interface in interfaces():
        if interface.inferred:
            warnings.append(
                f"could not read interface details; assuming {interface.address}/24. "
                "Install iproute2, or pass --host explicitly."
            )
        try:
            hosts.extend(sweep_range(interface, limit=1 << 20 if force else MAX_SWEEP_HOSTS))
        except SweepTooWide as exc:
            warnings.append(str(exc))
    return _dedupe(hosts), warnings


def _dedupe(hosts: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for host in hosts:
        if host not in seen:
            seen.add(host)
            ordered.append(host)
    return ordered
