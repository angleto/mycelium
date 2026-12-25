"""How Mycelium reads the coding-agent harnesses (Claude Code, Codex, Gemini
CLI, Antigravity ``agy``) and answers them, one adapter for each
(docs/adr/0078, docs/adr/0134 decision 10).

- :mod:`~agent_harness_adapters.vocabulary`: the closed types an adapter, the
  CLI and the server say things in. It imports nothing else of the package, so
  the server takes it alone.
- :mod:`~agent_harness_adapters.adapter`: what an adapter has to provide.
- :mod:`~agent_harness_adapters.hosts`: the adapters.
- :mod:`~agent_harness_adapters.discovery`: which of them are here.

Standard library only, on purpose. A hook imports this on every tool call of
every session, and the CLI with its HTTP client takes 0.7 to 0.9 s to start
where a bare interpreter takes 0.1 s (measured 2026-11-26): a hook that cost a
second of CPU per tool call across ten sessions would be a tax nobody agreed
to. For the same reason nothing is imported here.
"""
