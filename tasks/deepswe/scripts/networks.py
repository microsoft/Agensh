"""Private subnets for the stacks a runner starts side by side."""

from __future__ import annotations

import ipaddress
import json
import subprocess

# A team's own network, its edge, and the network of the agents of its skills, which exists only
# while a skill has one.
NETWORKS = ("default", "edge", "skills")


def occupied_subnets(commands) -> list[str]:
    """Subnets Docker's networks and the host's routes already use."""
    identifiers = commands.docker_capture("network", "ls", "--quiet").split()
    networks = json.loads(commands.docker_capture("network", "inspect", *identifiers)) if identifiers else []
    occupied = [row["Subnet"] for network in networks for row in ((network.get("IPAM") or {}).get("Config") or [])
                if row.get("Subnet")]
    try:
        routes = subprocess.run(["ip", "-j", "route"], capture_output=True, text=True, check=True)
        occupied.extend(row["dst"] for row in json.loads(routes.stdout) if row.get("dst") not in (None, "default"))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return occupied


def allocate_subnets(directories, occupied, pool: str) -> dict:
    """A /24 of `pool` for each network of each attempt, clear of `occupied`: {attempt directory:
    {network: CIDR}}. Left to Docker, a stack's networks come from address pools that hold about
    thirty in all, fewer than the stacks of one batch need."""
    whole = ipaddress.ip_network(pool)
    if whole.version != 4 or whole.prefixlen > 24:
        raise ValueError(f"The subnet pool {pool} must be an IPv4 network of at least a /24")
    used = [ipaddress.ip_network(cidr, strict=False) for cidr in occupied if cidr and cidr != "default"]
    used = [network for network in used if network.version == 4]
    available = (network for network in whole.subnets(new_prefix=24)
                 if not any(network.overlaps(other) for other in used))
    try:
        return {directory: {name: str(next(available)) for name in NETWORKS} for directory in directories}
    except StopIteration:
        raise ValueError(f"Not enough unused subnets in the pool {pool}") from None
