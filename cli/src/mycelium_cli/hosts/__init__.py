"""Built-in coding-agent host adapters discovered by presence (docs/adr/0078).

Each module in this package (whose name does not start with ``_``) exposes an
``ADAPTER`` conforming to :class:`mycelium_cli.agent_host.AgentHostAdapter`.
Nothing imports them from a central list: :func:`mycelium_cli.agent_host.discover_hosts`
scans this directory so a broken adapter fails alone.
"""
