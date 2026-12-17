# n3ppy

My personal coding agent, built on [OpenClaw](https://github.com/openclaw/openclaw), driven from Slack and reachable only over Tailscale,
including a safe framework for self-improvement.

## Three layers

| | What it is | Can the agent change it? |
| --- | --- | --- |
| **OpenClaw** | The agent runtime: upstream source, pinned tag, built into the image | No |
| **The harness** (this repo) | Docker Compose stack, sidecars, Makefile, deploy loop | Only through a pull request I merge |
| **The sandbox** (`sandbox/`, gitignored) | The agent's workspace, memory and runtime state | Yes, freely |

## Infrastructure and tools

| | What it gives the agent |
| --- | --- |
| **OpenClaw gateway** | The agent itself: Slack over Socket Mode, file and shell tools, git and GitHub through its own bot account |
| **OpenSearch** | A hybrid (keyword + vector) index of its workspace and repos, plus its own `agent-*` indices to use as it likes ([knowledge/](knowledge/)) |
| **Ollama** | Local CPU embeddings (`nomic-embed-text`) for the index and for OpenClaw's memory search |
| **Knowledge service** | MCP tools over the index: `knowledge_search`, `knowledge_get`, `knowledge_index`, `knowledge_status`, `knowledge_forget` ([knowledge/sidecar/](knowledge/sidecar/)) |
| **SearXNG + search shim** | Self-hosted web search, falling back to Perplexity when SearXNG is down ([search/](search/)) |
| **Health sidecar** | `GET /health`, the gate every self-deploy must pass ([health/](health/)) |
| **Reborn loop** | Host scripts that deploy the `n3ppy` branch whenever it moves, and roll back if unhealthy ([deploy/](deploy/)) |
| **ElevenLabs voice** | Optional text-to-speech on the gateway |

Everything binds the Tailscale IP or loopback.

## Self-improvement

The agent works on the shared `dev` branch, like I do. When it wants a change
live, it opens a pull request from `dev` into `n3ppy` and asks me about it in
Slack. Nothing happens until I merge it: the `n3ppy` branch is what the server
runs. Within a minute the host rebuilds the stack and
checks its health, and rolls back to the previous commit if it isn't healthy.
The flow is **merge → build → health check → (roll back)** (see
[deploy/](deploy/) and [docs/SETUP.md](docs/SETUP.md) §11).

## Run it

Deploy loop verified.

You need Docker, `make`, Tailscale, a Slack app in Socket Mode, an Anthropic
API key, and a GitHub bot account for the agent.

```bash
cp .env.example .env && chmod 600 .env   # fill it in
make deploy            # build, bootstrap, start, wait until healthy
make pair              # connect the Slack channel
make search-config     # point web search at the shim
make knowledge-config  # register the knowledge MCP tools
make verify
```

`make up`, `make down`, `make logs` and `make ps` cover day-to-day use, and
`make test` runs the unit tests. Full server setup is in
[docs/SETUP.md](docs/SETUP.md), and the design is in [wikis/](wikis/).

It isn't hardened for public exposure. Run it behind Tailscale only.

## Notes

- This repo starts from a clean snapshot of a private repo. The earlier history,
  including the agent's changes to itself, isn't included.
- A personal project, shared as is, with no support. [MIT licence](LICENSE).
