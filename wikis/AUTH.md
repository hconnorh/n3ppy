# n3ppy — Model Auth Spec

n3ppy authenticates to Anthropic with an **API key**.

## 1. How it works

- Create a key at console.anthropic.com and **set a spend cap** on it. The agent
  runs unattended and is driven from Slack, so the cap is the hard ceiling on
  what a runaway loop or a prompt injection can cost.
- The key goes into `.env` as `ANTHROPIC_API_KEY` (mode 600, never committed).
- `make bootstrap` (part of `make deploy`) onboards OpenClaw with that key. It
  becomes the `anthropic:default` auth profile, stored in the gateway's auth
  store under `sandbox/.openclaw`, never in the repo.
- The model is set in OpenClaw's config (`agents.defaults.model.primary`).
  Change it per session with `/model` in Slack.

## 2. Operations

| Task | Command |
|---|---|
| Check active auth | `docker compose run --rm --no-deps n3ppy node openclaw.mjs models status` |
| List auth profiles | `docker compose run --rm --no-deps n3ppy node openclaw.mjs models auth list` |
| Check/change model per session | `/model` in Slack |
| Rotate the key | update `.env`, then `make api-key` |

The stored profile takes precedence over the `ANTHROPIC_API_KEY` environment
variable, so changing `.env` alone does nothing: `make api-key` re-stores it.
A 401 "authentication failed" in Slack usually means the stored key is stale.

## 3. Limits and spend

When the key hits its spend cap or a rate limit, the in-flight reply **fails
with a visible error in the Slack thread**. Work is not queued or resumed. New
messages work again once the limit clears. This fail-closed behaviour is
deliberate: the agent never silently switches to another billing route.

## 4. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `auth store lock may be busy` | Misleading — any store write failure. Usually wrong file ownership (host UID ≠ 1000) breaking SQLite | `make fix-perms`, retry |
| `Failed to open the plugin state database` | Same ownership issue, different DB | `make fix-perms` |
| `startup migrations are already running` crash-loop | Stale 5-min migration lease from a killed process | Self-heals after the printed expiry; the container auto-restarts through it |
| `config is missing gateway.mode` | `openclaw.json` clobbered (e.g. a CLI write during migration) | Restore from `openclaw.json.last-good`, re-assert `gateway.mode=local`, `gateway.bind=lan` |

Rule of thumb: never run an `openclaw` CLI write while the gateway is
mid-crash-loop — let it stabilise or `docker compose stop n3ppy` first.
