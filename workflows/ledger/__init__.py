"""Income ledger (TR-021): append-only, local, never sent upstream.

Pure core in ``models``; the SQLite store and the chat service are the
shell. Replies carry ``LEDGER_REPLY_MARKER`` so the proxy keeps ledger
turns out of the history it forwards to any LLM.
"""

LEDGER_REPLY_MARKER = "[ledger]"
