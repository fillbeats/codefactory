"""The machine gateway (D-44): users' own computers connect here and run their Code Factory tasks.

Run it with ``python -m codefactory.worker.machines`` next to the workers; put it behind TLS at
``CF_MACHINE_PUBLIC_URL``. See ``docs/DECISIONS.md`` D-44 and ``codefactory.contracts.machines``.
"""

from codefactory.worker.machines.app import Gateway, MachineHub
from codefactory.worker.machines.composition import build_gateway
from codefactory.worker.machines.deps import GatewayDeps, HandshakeGate

__all__ = ["Gateway", "GatewayDeps", "HandshakeGate", "MachineHub", "build_gateway"]
