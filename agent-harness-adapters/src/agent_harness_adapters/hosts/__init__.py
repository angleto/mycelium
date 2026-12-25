"""Built-in coding-agent host adapters discovered by presence (docs/adr/0078).

Each module in this package (whose name does not start with ``_``) exposes an
``ADAPTER`` conforming to :class:`agent_harness_adapters.adapter.AgentHostAdapter`.
Nothing imports them from a central list: :func:`agent_harness_adapters.discovery.discover_hosts`
scans this directory so a broken adapter fails alone.
"""
