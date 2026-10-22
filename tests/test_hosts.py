"""Host enumeration: what a scan should probe, and what it must refuse to.

The fixtures are this machine's real `ip -j -4 addr` and `neigh` output, with the MAC
addresses replaced -- a device fingerprint is not something to commit. Everything else is
verbatim, which matters: the interesting cases here are all things a hand-written fixture
would not have thought of. A real box has a /24 wired interface, two docker bridges that
are /16, a FAILED neighbour and five with no link-layer address at all.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ramp.provider import hosts
from ramp.provider.hosts import (
    MAX_SWEEP_HOSTS,
    Interface,
    SweepTooWide,
    interfaces,
    neighbours,
    seeds,
    sweep_range,
)

FIXTURES = Path(__file__).parent / "fixtures" / "net"


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve the recorded `ip` output instead of running the real binary."""
    addr = json.loads((FIXTURES / "ip_addr.json").read_text())
    neigh = json.loads((FIXTURES / "ip_neigh.json").read_text())

    def fake(*args: str) -> list[dict]:
        return neigh if args[0] == "neigh" else addr

    monkeypatch.setattr(hosts, "_ip_json", fake)


class TestInterfaces:
    def test_the_prefix_is_read_not_assumed(self, recorded: None) -> None:
        """The whole point of reading `ip` rather than truncating at three octets."""
        wired = next(i for i in interfaces() if i.name == "enp42s0")
        assert wired.prefixlen == 24
        assert wired.address == "192.0.2.20"
        assert not wired.inferred

    def test_docker_bridges_are_skipped(self, recorded: None) -> None:
        """They are /16s full of containers. Sweeping one finds docker."""
        assert [i.name for i in interfaces()] == ["enp42s0"]

        every = {i.name: i.virtual for i in interfaces(include_virtual=True)}
        assert every["docker0"] is True
        assert every["br-dd2d6c6c33ac"] is True
        assert every["enp42s0"] is False

    def test_loopback_is_not_an_interface_to_sweep(self, recorded: None) -> None:
        """`lo` is scope host. It is a seed, but its /8 is not a range."""
        assert "lo" not in {i.name for i in interfaces(include_virtual=True)}

    def test_a_missing_ip_binary_falls_back_and_says_so(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(hosts, "_ip_json", lambda *a: None)
        monkeypatch.setattr(hosts, "_ifconfig_text", lambda: None)
        monkeypatch.setattr(hosts, "_arp_text", lambda: None)
        monkeypatch.setattr(
            hosts, "_inferred_interface", lambda: Interface("?", "10.1.2.3", 24, inferred=True)
        )
        found = interfaces()

        assert [i.address for i in found] == ["10.1.2.3"]
        assert found[0].inferred, "an assumed prefix must be marked as one"

        _, warnings = seeds(deep=True)
        assert any("assuming" in w for w in warnings)


class TestNeighbours:
    def test_only_hosts_that_actually_answered(self, recorded: None) -> None:
        """A FAILED entry is a question the kernel asked and nobody answered."""
        raw = json.loads((FIXTURES / "ip_neigh.json").read_text())
        found = neighbours()

        failed = {e["dst"] for e in raw if "FAILED" in e.get("state", [])}
        assert failed, "fixture should contain a FAILED entry"
        assert not (failed & set(found))

        usable = sum(
            1
            for e in raw
            if e.get("lladdr")
            and "FAILED" not in e.get("state", [])
            and not e["dev"].startswith(("docker", "br-", "veth"))
        )
        assert len(found) == usable
        assert "192.0.2.24" in found, "the main endpoint's host is a neighbour"

    def test_container_neighbours_do_not_leak_in(self, recorded: None) -> None:
        """A REACHABLE entry on a docker bridge is a container, not a LAN host.

        Filtering on the interface rather than the address is what catches this: the
        fixture's container is 172.18.0.2, which no address-shaped rule would exclude
        without also excluding a legitimate 172.16/12 network.
        """
        assert "172.18.0.2" in {e["dst"] for e in json.loads(
            (FIXTURES / "ip_neigh.json").read_text()
        )}
        assert "172.18.0.2" not in neighbours()

    def test_no_duplicates(self, recorded: None) -> None:
        found = neighbours()
        assert len(found) == len(set(found))


class TestSweeping:
    def test_a_24_expands_to_its_usable_hosts(self) -> None:
        addresses = sweep_range(Interface("eth0", "192.0.2.20", 24))

        assert len(addresses) == 254
        assert addresses[0] == "192.0.2.1"
        assert addresses[-1] == "192.0.2.254"
        assert "192.0.2.0" not in addresses
        assert "192.0.2.255" not in addresses

    def test_a_16_refuses_rather_than_probing_65k_addresses(self) -> None:
        """docker0 in the fixture is a real /16. Nobody typed that on purpose."""
        with pytest.raises(SweepTooWide, match="65534 hosts"):
            sweep_range(Interface("docker0", "172.17.0.1", 16))

    def test_the_guard_can_be_lifted_deliberately(self) -> None:
        addresses = sweep_range(Interface("docker0", "172.17.0.1", 16), limit=1 << 20)
        assert len(addresses) == 65534

    def test_the_limit_is_a_22(self) -> None:
        assert len(sweep_range(Interface("eth0", "10.0.0.1", 22))) == MAX_SWEEP_HOSTS


class TestSeeds:
    def test_shallow_is_loopback_plus_what_the_kernel_knows(self, recorded: None) -> None:
        found, warnings = seeds()

        assert found[0] == "127.0.0.1"
        assert set(found[1:]) == set(neighbours())
        assert not warnings

    def test_deep_adds_the_whole_range_without_losing_the_neighbours(
        self, recorded: None
    ) -> None:
        shallow, _ = seeds()
        deep, warnings = seeds(deep=True)

        assert set(shallow) <= set(deep)
        assert len(deep) == 255, "a /24 plus loopback, deduplicated"
        assert not warnings, "the wired /24 is well inside the guard"

    def test_a_too_wide_interface_warns_instead_of_sweeping(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(hosts, "_ip_json", lambda *a: None)
        monkeypatch.setattr(hosts, "_ifconfig_text", lambda: None)
        monkeypatch.setattr(hosts, "_arp_text", lambda: None)
        monkeypatch.setattr(
            hosts, "_inferred_interface", lambda: Interface("eth0", "10.0.0.5", 8)
        )
        found, warnings = seeds(deep=True)

        assert found == ["127.0.0.1"], "nothing was swept"
        assert any("--force" in w for w in warnings)


@pytest.fixture
def recorded_bsd(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve recorded ifconfig / arp -an instead of running the binaries."""
    ifconfig = (FIXTURES / "ifconfig.txt").read_text()
    arp = (FIXTURES / "arp_an.txt").read_text()
    monkeypatch.setattr(hosts, "_ip_json", lambda *a: None)
    monkeypatch.setattr(hosts, "_ifconfig_text", lambda: ifconfig)
    monkeypatch.setattr(hosts, "_arp_text", lambda: arp)


class TestIfconfigAndArp:
    """macOS (and Linux without iproute2): prefix length still comes from the kernel."""

    def test_the_prefix_is_read_from_the_netmask(self, recorded_bsd: None) -> None:
        wired = next(i for i in interfaces() if i.name == "en0")
        assert wired.prefixlen == 24
        assert wired.address == "192.0.2.20"
        assert not wired.inferred

        wide = next(i for i in interfaces() if i.name == "en1")
        assert wide.prefixlen == 22

    def test_loopback_is_not_an_interface_to_sweep(self, recorded_bsd: None) -> None:
        assert "lo0" not in {i.name for i in interfaces(include_virtual=True)}

    def test_tunnel_and_bridge_are_virtual(self, recorded_bsd: None) -> None:
        names = {i.name for i in interfaces()}
        assert "utun0" not in names
        assert "bridge0" not in names
        every = {i.name: i.virtual for i in interfaces(include_virtual=True)}
        assert every["utun0"] is True
        assert every["bridge0"] is True

    def test_incomplete_arp_is_skipped(self, recorded_bsd: None) -> None:
        found = neighbours()
        assert "192.0.2.99" not in found
        assert "192.0.2.24" in found
        assert "192.0.2.1" in found

    def test_neighbours_on_virtual_interfaces_do_not_leak_in(self, recorded_bsd: None) -> None:
        found = neighbours()
        assert "10.8.0.1" not in found
        assert "192.168.2.2" not in found
        assert "10.1.2.4" in found

    def test_a_non_contiguous_netmask_is_ignored(self) -> None:
        text = (
            "en0: flags=8863<UP,BROADCAST> mtu 1500\n"
            "	inet 192.0.2.20 netmask 0xffff00ff broadcast 192.0.2.255\n"
        )
        assert hosts._interfaces_from_ifconfig(text) == []

