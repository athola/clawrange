"""Is this machine online? One question, asked before blaming a LAN source.

A machine that lost its network cannot reach Home Assistant either, and the
two look the same from a failed fetch (TR-033).
"""

import asyncio
import logging

logger = logging.getLogger("clawrange.connectivity")

# Hosts the stack already talks to, so a probe tells nobody anything new. A
# TCP connect needs DNS and a route, the two things an offline machine lacks.
PROBE_HOSTS = (("api.telegram.org", 443), ("openrouter.ai", 443))
PROBE_TIMEOUT_S = 5.0


async def _connects(host: str, port: int, timeout: float) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except (OSError, TimeoutError):
        return False
    writer.close()
    return True


async def online(timeout: float = PROBE_TIMEOUT_S) -> bool:
    """True when any probe host accepts a connection. Never raises."""
    results = await asyncio.gather(
        *(_connects(host, port, timeout) for host, port in PROBE_HOSTS)
    )
    if not any(results):
        logger.warning("offline: no probe host accepted a connection")
    return any(results)
