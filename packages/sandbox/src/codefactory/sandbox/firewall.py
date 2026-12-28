"""A sandbox reaches the internet, never the private network it runs in (D-45).

A container on Docker's default network can connect to everything its host can: other machines on the network, a cloud
host's metadata service (which hands out credentials) and, with Docker Desktop, even services listening only on the
user's own 127.0.0.1. The code in a sandbox is chosen by an agent that reads untrusted repositories, so private,
link-local and host addresses are refused, except the ``host:port`` pairs the task needs (its model endpoint).

The rules are iptables rules in the sandbox's own network namespace, set by a short-lived helper container that joins it
with ``NET_ADMIN``. The sandbox has no capabilities at all, so nothing in it can change them. They are set before the
agent starts, and a sandbox whose rules could not be set is never used.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from codefactory.core import SandboxError

BLOCKED_V4 = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",  # carrier-grade NAT, also used inside clouds and VPNs
    "169.254.0.0/16",  # link-local: the cloud metadata service
    "172.16.0.0/12",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "224.0.0.0/4",
    "240.0.0.0/4",
)
BLOCKED_V6 = ("fc00::/7", "fe80::/10", "ff00::/8", "64:ff9b::/96", "::ffff:0:0/96")

_TARGET = re.compile(r"^(?P<host>[A-Za-z0-9]([A-Za-z0-9.-]{0,252}[A-Za-z0-9])?):(?P<port>[0-9]{1,5})$")

# Arguments: the user the rules are for ("-": everyone), then host:port pairs that stay reachable.
SCRIPT = f"""\
set -eu
who=$1; shift
match=""
if [ "$who" != "-" ]; then match="-m owner --uid-owner $who"; fi
v4() {{ iptables -w 10 "$@"; }}
v6() {{ ip6tables -w 10 "$@"; }}
v4 -D OUTPUT $match -j CF_EGRESS 2>/dev/null || true
v4 -F CF_EGRESS 2>/dev/null || v4 -N CF_EGRESS
v4 -A CF_EGRESS -o lo -j RETURN
v4 -A CF_EGRESS -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
for ns in $(sed -n 's/^nameserver[[:space:]]*//p' /etc/resolv.conf); do
  case $ns in *:*) continue;; esac
  v4 -A CF_EGRESS -d "$ns" -p udp --dport 53 -j RETURN
  v4 -A CF_EGRESS -d "$ns" -p tcp --dport 53 -j RETURN
done
for target in "$@"; do
  host=${{target%:*}}; port=${{target##*:}}
  for ip in $(getent ahostsv4 "$host" | awk '{{print $1}}' | sort -u); do
    v4 -A CF_EGRESS -d "$ip" -p tcp --dport "$port" -j RETURN
  done
done
for net in {" ".join(BLOCKED_V4)}; do v4 -A CF_EGRESS -d "$net" -j REJECT; done
v4 -I OUTPUT $match -j CF_EGRESS
if [ -n "$(grep -v ' lo$' /proc/net/if_inet6 2>/dev/null || true)" ]; then
  v6 -D OUTPUT $match -j CF_EGRESS 2>/dev/null || true
  v6 -F CF_EGRESS 2>/dev/null || v6 -N CF_EGRESS
  v6 -A CF_EGRESS -o lo -j RETURN
  v6 -A CF_EGRESS -p ipv6-icmp -j RETURN
  v6 -A CF_EGRESS -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
  for net in {" ".join(BLOCKED_V6)}; do v6 -A CF_EGRESS -d "$net" -j REJECT; done
  v6 -I OUTPUT $match -j CF_EGRESS
fi
echo applied
"""


def check_targets(targets: Iterable[str]) -> tuple[str, ...]:
    """The ``host:port`` pairs, checked: they become arguments of the rules."""
    checked: list[str] = []
    for target in targets:
        match = _TARGET.fullmatch(target.strip())
        if match is None or not 0 < int(match["port"]) < 65536:
            raise SandboxError("private_allow_invalid", f"Not a host:port a sandbox may reach: {target!r}.")
        if target.strip() not in checked:
            checked.append(target.strip())
    return tuple(checked)


def firewall_args(targets: Iterable[str], *, uid: int | None = None) -> list[str]:
    """``sh`` arguments that set the rules: for everyone in the network namespace, or only for user ``uid``."""
    return ["-c", SCRIPT, "cf-firewall", "-" if uid is None else str(int(uid)), *check_targets(targets)]
