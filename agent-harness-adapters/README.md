# agent-harness-adapters

How [Mycelium](https://github.com/angleto/mycelium) reads the coding-agent
harnesses (Claude Code, Codex, Gemini CLI, Antigravity `agy`) and answers them.
Each harness runs its hooks with a payload of its own and expects an answer of
its own; an adapter turns the first into one vocabulary and the vocabulary into
the second.

| Module | What it holds |
| --- | --- |
| `agent_harness_adapters.vocabulary` | the closed types everything is said in. It imports nothing else of the package, because the server needs these and no adapter |
| `agent_harness_adapters.adapter` | what an adapter provides |
| `agent_harness_adapters.hosts` | the four adapters, one module each |
| `agent_harness_adapters.delivery` | what delivering needs of a host: the events, the outputs that answer them, the limit of each text, and what a host lacks |
| `agent_harness_adapters.files` | the files a call touched, and what could not be told of them |
| `agent_harness_adapters.records` | what a reader's own transcript says since it was last read: which texts arrived, by digest, its compactions, the calls that settled |
| `agent_harness_adapters.kit` | the kit's own command, recognised among the settled calls |
| `agent_harness_adapters.evaluator` | what a reader is told at an event, from a delivery bundle and what it was told before. It imports nothing else of the package, because the server runs it too ([the bundle](https://github.com/angleto/mycelium/blob/main/docs/delivery-bundle.md)) |
| `agent_harness_adapters.deliverer` | the shape of whoever decides what to deliver, which a hook looks for on its machine |
| `agent_harness_adapters.registration` | the entries that make a host's hooks deliver, the same rule for every host |
| `agent_harness_adapters.discovery` | which adapters there are, and which of their hosts are on this machine |

The standard library is its only dependency, and `mycelium_cli` is not one: what
the caller keeps (the state of a session, the spelling of its hook's options)
reaches an adapter as an argument. Why it is a package of its own, and one and
not two, is in
[ADR-0134](https://github.com/angleto/mycelium/blob/main/docs/adr/0134-delivering-is-not-observing.md),
decision 10.

It is a member of Mycelium's workspace and is not published on its own. The CLI
and the server's core depend on it, and it ships with them.

## Licence

AGPL-3.0-or-later, with the attribution Mycelium requires under section 7(b) of
that licence:

    Based on Mycelium (https://github.com/angleto/mycelium),
    Copyright (c) Angelo Leto. Licensed under AGPL-3.0-or-later.

A separate commercial licence is available, on the terms of the rest of the
repository: see its `LICENSE` and `NOTICE` files.
