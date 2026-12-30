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

import ipaddress
import itertools
import re
from collections.abc import Iterable
from pathlib import Path

from codefactory.core import SandboxError

BLOCKED_V4 = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",  # carrier-grade NAT, also used inside clouds and VPNs
    "168.63.129.16/32",  # Azure's platform service, on a public-looking address
    "169.254.0.0/16",  # link-local: the cloud metadata service
    "172.16.0.0/12",
    "192.0.0.0/24",  # protocol assignments; Oracle's metadata service
    "192.168.0.0/16",
    "198.18.0.0/15",
    "224.0.0.0/4",
    "240.0.0.0/4",
)
BLOCKED_V6 = (
    "fc00::/7",
    "fe80::/10",
    "fec0::/10",  # what fc00::/7 was before
    "ff00::/8",
    "64:ff9b::/96",  # an IPv4 address in an IPv6 one, a private one too: NAT64, here and in the next line
    "64:ff9b:1::/48",
    "2002::/16",  # 6to4
    "2001::/32",  # Teredo
    "::ffff:0:0/96",
)
EVERY_USER = "-"
UNPRIVILEGED = "1-4294967294"
"""Everyone but root: in the machine image, whatever user a task runs as."""

_TARGET = re.compile(r"^(?P<host>[A-Za-z0-9]([A-Za-z0-9.-]{0,252}[A-Za-z0-9])?):(?P<port>[0-9]{1,5})$")
_WHO = re.compile(r"^(-|[0-9]+(-[0-9]+)?)$")

# Arguments: whom the rules are for, then host:port pairs that stay reachable, then "!" + address to refuse as well.
# The new rules are complete before they take effect and before the old ones go: there is no moment without rules.
SCRIPT = f"""\
set -eu
who=$1; shift
match=""
if [ "$who" != "-" ]; then match="-m owner --uid-owner $who"; fi
new="CF_E_$$_$(date +%s)"
swap() {{
  "$1" -w 10 -I OUTPUT $match -j "$new"
  "$1" -w 10 -S OUTPUT | grep -- ' -j CF_E_' | grep -v -- " -j $new\\$" | sed 's/^-A/-D/' | while read -r rule; do
    "$1" -w 10 $rule
  done
  for old in $("$1" -w 10 -S | sed -n 's/^-N \\(CF_E_[0-9_]*\\)$/\\1/p'); do
    if [ "$old" != "$new" ]; then "$1" -w 10 -F "$old"; "$1" -w 10 -X "$old"; fi
  done
}}
v4() {{ iptables -w 10 "$@"; }}
v6() {{ ip6tables -w 10 "$@"; }}
has_v6=""
if [ -n "$(grep -v ' lo$' /proc/net/if_inet6 2>/dev/null || true)" ]; then has_v6=1; fi
v4 -N "$new"
v4 -A "$new" -o lo -j RETURN
v4 -A "$new" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
if [ -n "$has_v6" ]; then
  v6 -N "$new"
  v6 -A "$new" -o lo -j RETURN
  v6 -A "$new" -p ipv6-icmp -j RETURN
  v6 -A "$new" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
fi
for ns in $(sed -n 's/^nameserver[[:space:]]*//p' /etc/resolv.conf); do
  case $ns in
    *:*)
      if [ -n "$has_v6" ]; then
        v6 -A "$new" -d "${{ns%%%*}}" -p udp --dport 53 -j RETURN
        v6 -A "$new" -d "${{ns%%%*}}" -p tcp --dport 53 -j RETURN
      fi
      continue;;
  esac
  v4 -A "$new" -d "$ns" -p udp --dport 53 -j RETURN
  v4 -A "$new" -d "$ns" -p tcp --dport 53 -j RETURN
done
for item in "$@"; do
  case $item in '!'*) continue;; esac
  host=${{item%:*}}; port=${{item##*:}}
  for ip in $(getent ahostsv4 "$host" | awk '{{print $1}}' | sort -u); do
    v4 -A "$new" -d "$ip" -p tcp --dport "$port" -j RETURN
  done
done
for net in {" ".join(BLOCKED_V4)}; do v4 -A "$new" -d "$net" -j REJECT; done
if [ -n "$has_v6" ]; then
  for net in {" ".join(BLOCKED_V6)}; do v6 -A "$new" -d "$net" -j REJECT; done
fi
for item in "$@"; do
  case $item in
    '!'*:*) if [ -n "$has_v6" ]; then v6 -A "$new" -d "${{item#!}}" -j REJECT; fi;;
    '!'*) v4 -A "$new" -d "${{item#!}}" -j REJECT;;
  esac
done
swap iptables
if [ -n "$has_v6" ]; then swap ip6tables; fi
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


def check_blocks(blocks: Iterable[str]) -> tuple[str, ...]:
    """Addresses or networks to refuse as well, checked and in canonical form."""
    checked: list[str] = []
    for block in blocks:
        try:
            network = str(ipaddress.ip_network(block.strip(), strict=False))
        except ValueError:
            raise SandboxError("sandbox_block_invalid", f"Not an address or network to block: {block!r}.") from None
        if network not in checked:
            checked.append(network)
    return tuple(checked)


def firewall_args(targets: Iterable[str], *, who: str = EVERY_USER, block: Iterable[str] = ()) -> list[str]:
    """``sh`` arguments that set the rules, for everyone in the network namespace or a range of user ids."""
    if _WHO.fullmatch(who) is None:
        raise ValueError(f"not a user id range: {who!r}")
    return ["-c", SCRIPT, "cf-firewall", who, *check_targets(targets), *(f"!{b}" for b in check_blocks(block))]


def own_addresses(proc_net: Path = Path("/proc/net")) -> tuple[str, ...]:
    """This computer's own addresses (Linux). A sandbox on it reaches a public one directly, from inside: past the
    provider's firewall that keeps the internet out. With IPv6 the other computers of a home or an office have
    public addresses as well, so there it is the whole network the computer is in. Empty where it cannot be read
    (macOS, a worker in a container with a network of its own: list them in ``CF_SANDBOX_BLOCK``)."""
    found: list[str] = []
    try:
        lines = (proc_net / "fib_trie").read_text().splitlines()
        for before, line in itertools.pairwise(lines):
            if "/32 host LOCAL" in line and "|--" in before:
                found.append(before.split("|--", 1)[1].strip())
    except OSError:
        pass
    try:
        for line in (proc_net / "if_inet6").read_text().splitlines():
            digits, _, prefix = line.split()[:3]
            # An address by itself (/128, as DHCP gives it out) is in a /64 like the others.
            length = min(int(prefix, 16), 64)
            found.append(str(ipaddress.IPv6Network((int(digits, 16), max(length, 48)), strict=False)))
    except (OSError, ValueError):
        pass
    public = [a for a in found if ipaddress.ip_network(a).network_address.is_global]
    return tuple(dict.fromkeys(public))
