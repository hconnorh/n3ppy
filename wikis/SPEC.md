# SPEC — n3ppy

A personal coding agent on OpenClaw: it reads repos, proposes and makes
changes, and answers questions, driven from a private Slack channel. It runs on
one small VPS and is reachable only over Tailscale.

The knowledge index and web search have their own specs:
[OPENSEARCH-SPEC.md](OPENSEARCH-SPEC.md) and [SEARCH-SPEC.md](SEARCH-SPEC.md).
Setup steps live in [docs/SETUP.md](../docs/SETUP.md).

## Goals

- Always on, and reachable from laptop and phone through Slack.
- Survives restarts and reboots without re-pairing Slack.
- Everything the agent changes is a reviewable git commit.
- The agent can improve its own harness, but only through a pull request I
  merge.

**Not goals:** anything touching money, public internet exposure, local
reasoning models (local inference is limited to text embeddings), running
the agent on other machines.

## Three layers, three owners

The design rests on keeping who-writes-what separate. Two writers on one path
end in clobbering.

| Layer | Where | Written by | Versioned in |
| --- | --- | --- | --- |
| **OpenClaw runtime** | Upstream source at a pinned tag, built into the image | Upstream | Not here. Bumping the tag is a deliberate upgrade. |
| **The harness** | This repo: Compose, sidecars, Makefile, deploy scripts | Me, and the agent through PRs I merge | This repo |
| **The sandbox** | `sandbox/` (gitignored): workspace, memory, runtime state | The agent and OpenClaw | The workspace is its own repo, pushed by the agent |

Config flows laptop → GitHub → server. The workspace flows the other way.

## Host

One VPS: 4 vCPU, 8 GB RAM, 80 GB disk, Ubuntu LTS. The reference box is a
Hetzner CX33, about €10 a month with backups.

- **Access:** Tailscale only. Public SSH is closed at the provider firewall.
  The provider's web console is the break-glass path.
- **Admin:** a non-root sudo user with key-only SSH. Root login is disabled.
- **Containers** run as uid 1000 wherever the image allows.

## The container stack

| Container | Role | Memory cap |
| --- | --- | --- |
| `n3ppy` | OpenClaw gateway, built from pinned source | 4 GB |
| `n3ppy-health` | Authenticated `GET /health`, which probes the gateway | 256 MB |
| `n3ppy-searxng`, `n3ppy-search-shim` | Web search ([SEARCH-SPEC](SEARCH-SPEC.md)) | 1 GB, 256 MB |
| `n3ppy-opensearch`, `n3ppy-ollama`, `n3ppy-knowledge` | Knowledge index ([OPENSEARCH-SPEC](OPENSEARCH-SPEC.md)) | 1.5 GB, 2.5 GB, 512 MB |

The caps add up to more than 8 GB on purpose. They are ceilings, not
reservations. What matters is the measured idle total (`make stats`), which
should stay under 5 GB.

**Rules that never bend:**

- No `docker.sock` in any container. It is root on the host.
- Nothing binds `0.0.0.0`. The gateway and health ports bind the Tailscale IP,
  and everything else binds loopback or nothing. `make audit` checks this.
- Narrow mounts only: `sandbox/` subfolders, never `$HOME` or `/`.
- Every container has a memory limit and `no-new-privileges`.

**How the gateway is wired:**

- It listens on all interfaces *inside* its container, so the published port
  and the health sidecar can reach it. Host exposure is still only the
  Tailscale bind, plus `OPENCLAW_GATEWAY_TOKEN`.
- Slack uses Socket Mode, an outbound WebSocket, so there is no inbound
  callback URL and the firewall stays shut.
- Three bind mounts persist state:
  - `sandbox/.openclaw` holds config and sessions;
  - `sandbox/workspace` holds the agent's files;
  - `sandbox/.openclaw-auth` holds the auth profiles (without it, Slack
    pairing dies with the container).

## Secrets

All secrets live in one `.env`, mode 600, never committed. Sidecars get only
the variables they need, never the whole file. Two keys are kept out of it on
purpose, because the gateway reads the whole `.env`:

- **The Perplexity key** lives in `.env.search`, which only the search shim
  reads.
- **Ollama variables** are never set there at all.

| Secret | Scope |
| --- | --- |
| Anthropic API key | With a spend cap ([AUTH.md](AUTH.md)) |
| Slack bot and app tokens | One workspace, one private channel |
| GitHub PAT | The agent's own bot account, reaching only the repos it works on |
| Gateway and health tokens | Random, `openssl rand -hex 32` |

## Security model

**The main threat is prompt injection, not host compromise.** Anyone who can
post in the channel, and any text the agent reads (a README, a web page, an
indexed PDF), can try to steer an agent that has a shell and credentials.

| Control | What it limits |
| --- | --- |
| Private Slack channel, allowlist-only | Who can address the agent |
| Tailscale-only ports | Who can reach the stack at all |
| Container isolation, narrow mounts, no `docker.sock` | What a compromised agent can touch on the host |
| Bot account with the Write role; branch protection on `n3ppy` or `REBORN_APPROVER` | What it can push, and that only my merges deploy |
| API spend cap | The cost of a runaway loop |
| Health-gated deploys with automatic rollback | That a bad harness change cannot stay running |

**Known gaps:**

- Docker is not a security boundary against a container escape.
- Exec approvals are not configured. Turning them on, with an allowlist for its internal services, is
  suggested.
- The agent can push to the repos its PAT covers. That is its job, and also
  what an injection would abuse, so keep the PAT's scope tight.

## Self-improvement

The `n3ppy` branch is the deployed state: whatever is on it on GitHub is
what the server runs. `dev` is the shared working branch: the agent commits and
pushes there (never forced), as I do. To deploy, it opens a pull request from
`dev` into `n3ppy` and posts it to Slack. When I merge it, the
host deploys the new tip within a minute: it rebuilds, requires `GET /health`
to return 200, and otherwise rolls back to the last good commit. A failed
commit is not retried until the branch moves again. Only I can move `n3ppy`:
branch protection, or the runner checking GitHub's activity log for who moved
it (`REBORN_APPROVER`). The details are in [docs/SETUP.md](../docs/SETUP.md)
§11 and [deploy/](../deploy/).

Why the deploy runs on the host: `make up` recreates the agent's own
container, so a redeploy started from inside would kill itself halfway. A
systemd timer on the host watches the branch, does the work and reports to
Slack.

## Backup and recovery

| What | How | Recovers from |
| --- | --- | --- |
| Harness | This repo | Rebuilding from scratch |
| Agent workspace | Its own GitHub repo | Losing the box |
| Agent's own OpenSearch indices | `make knowledge-snapshot` | The agent deleting its data |
| Whole box | Provider backups and a pre-install snapshot | "I broke it" |

`.env` and session state are not backed up. Rebuilding means copying `.env`
over again and re-pairing Slack, which is accepted.

## Operating it

- **Weekly:** `make prune` (Docker eats disk), `make knowledge-snapshot`,
  review the agent's commits, check API spend.
- **Upgrade OpenClaw:** take a snapshot, bump the pinned tag in
  `docker-compose.yml` (in two places), `make build up wait`, check a Slack
  round-trip. Roll back to the snapshot if it breaks.
- **Monitoring:** `make ps`, `make stats`, `make logs`, `make audit`.

## Later, maybe

- A wrapper image adding a few tools the agent lacks (`gh`, `rg`, `jq`).
- A Docker-in-Docker sidecar, so the agent can run tests before it asks to
  deploy.
- Exec approvals with an allowlist.
