"""Homelab watch over Home Assistant, Uptime Kuma and the router census.

A pure core (``models``, ``parse``, ``findings``, ``report``, ``security``)
gets its observations and clock from the shell around it: ``config`` reads
the private file, ``sources`` fetches, ``service`` and ``security_service``
keep state in the brain database and send to Telegram. See
``docs/homelab-guide.md``.
"""

# First line of every !home / !net reply. llm_proxy drops assistant turns that
# carry it from the history it forwards upstream: replies hold entity names and
# hostnames that are attacker-chosen and must never reach a model.
HOMELAB_REPLY_MARKER = "[homelab]"

# Reply for any homelab command when the profile has no usable homelab block.
HOMELAB_NOT_CONFIGURED = "Homelab watch is not configured."
