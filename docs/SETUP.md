# SETUP.md — deploying n3ppy to a VPS

How to take a blank Linux VM to a running n3ppy, including the hand steps that
no make target covers. Follow it top to bottom.

The design reasoning lives in [SPEC.md](../wikis/SPEC.md). Section 11 covers
the self-improvement loop.

Placeholders: `<host>` is your SSH alias for the server, `<admin-user>` its
admin account, `<tailscale-ip>` its Tailscale address (`100.x.y.z`). `laptop$`
runs on your own machine, `server$` on the VM.

> n3ppy expects to be reached **only over Tailscale**. It is not hardened for
> public exposure: the gateway and health ports bind the Tailscale IP, and the
> rest bind loopback. Don't change that.

---

## 0. What you end up with

| | |
| --- | --- |
| Host | A Linux VPS with 4 vCPU and at least 8 GB RAM (the reference box is a Hetzner CX33 running Ubuntu LTS). Under 8 GB, the OpenClaw source build runs out of memory. |
| Access | SSH with keys only, root login disabled, fail2ban; Tailscale (with Tailscale SSH) for everything else |
| Code | `~/n3ppy`, a clone of your harness repo, on the `n3ppy` branch |
| Secrets | `~/n3ppy/.env`, mode 600 |
| Stack | 7 long-running containers + 2 one-shots, every port bound to the Tailscale IP or loopback |
| Self-redeploy | `n3ppy-reborn.timer`, polling the `n3ppy` branch every 60 s; deploys what you merge, rolls back if unhealthy |

Expect about 90 minutes from a blank VM. The first `make build` takes 15–30 of
them, and indexing repos runs another 10–30 in the background.

---

## 1. Before the server exists

- **Accounts.**
  - An Anthropic API key with a spend cap ([AUTH.md](../wikis/AUTH.md)).
  - A Slack app in Socket Mode, with a bot token and an app-level token, and
    a private channel with the bot invited.
  - A separate **bot GitHub account** for the agent, with a PAT (see §11).
  - Your copy of this repo (`SELF_REPO`) and an empty repo for the agent's
    workspace (`WORKSPACE_REPO`). Both can be on your personal account or in
    an organisation.
- **`.env`**, filled in from `.env.example`. `make preflight` refuses to run
  while any required key is empty. On the server, `TAILNET_IP` is the server's
  Tailscale IP, never `0.0.0.0`. Generate each random value with
  `openssl rand -hex 32`. `ELEVENLABS_API_KEY` and `VOICE_ID` can stay empty
  for a text-only agent.
- **Tailscale** on your laptop.
- **Only one stack at a time.** A laptop stack and a server stack would share
  one Slack app, so Slack would split messages between them. Run `make down`
  on one before the other comes up.

---

## 2. Provision the VM

1. Create a 4 vCPU / 8 GB / 80 GB VM with Ubuntu LTS. Add your laptop's
   **SSH public key** at creation.
2. Turn on the provider's **backups**, and take a **snapshot** after §5, before
   the stack is deployed. That snapshot is your clean-box rollback point.
3. **Firewall:** at the provider, allow nothing inbound except SSH (22) while
   you set up. Once Tailscale SSH works (§4), close 22 as well.

Add an alias to your `~/.ssh/config`:

```
Host <host>
    HostName <public-ip>          # switch to <tailscale-ip> after §4
    User <admin-user>
```

---

## 3. First login and host hardening

```bash
# as root, once — create the admin user and move the key over
adduser <admin-user>
usermod -aG sudo <admin-user>
install -d -m 700 -o <admin-user> -g <admin-user> /home/<admin-user>/.ssh
install -m 600 -o <admin-user> -g <admin-user> /root/.ssh/authorized_keys /home/<admin-user>/.ssh/authorized_keys
```

Log in as `<admin-user>` and lock SSH down:

```bash
server$ sudo vim /etc/ssh/sshd_config
    PermitRootLogin no
    PasswordAuthentication no
    PubkeyAuthentication yes
    KbdInteractiveAuthentication no
server$ sudo systemctl restart ssh
```

Keep the current session open, and test a **new** connection before you close
it.

```bash
server$ sudo apt update
server$ sudo apt install -y fail2ban ufw
server$ sudo systemctl enable --now fail2ban
server$ sudo fail2ban-client status sshd      # jail listed
```

`unattended-upgrades` is usually on by default in Ubuntu images. Leave it on.

---

## 4. Tailscale

```bash
server$ curl -fsSL https://tailscale.com/install.sh | sh
server$ sudo tailscale up --ssh
server$ tailscale ip -4                       # <tailscale-ip>: this is TAILNET_IP
```

`--ssh` turns on Tailscale SSH, so `ssh <admin-user>@<tailscale-ip>` works
from any device on your tailnet. Point your `Host <host>` alias at
`<tailscale-ip>` now, then turn on the host firewall:

```bash
server$ sudo ufw default deny incoming
server$ sudo ufw allow in on tailscale0
server$ sudo ufw allow 22/tcp                 # drop this once you rely on Tailscale SSH alone
server$ sudo ufw enable
```

**Optional, for pairing the OpenClaw phone app.** The gateway serves plain HTTP
on the Tailscale IP. `tailscale serve` puts a tailnet-only HTTPS name in front
of it, which the app's QR flow accepts. Do this after §7, once the gateway
exists:

```bash
server$ sudo tailscale serve --bg --https=443 http://<tailscale-ip>:18789
server$ tailscale serve status                # https://<host>.<tailnet>.ts.net (tailnet only)
server$ docker exec n3ppy node openclaw.mjs qr --url wss://<host>.<tailnet>.ts.net
```

---

## 5. Docker and the one kernel check

```bash
server$ sudo apt install -y docker.io docker-compose-v2 docker-buildx make git curl python3
server$ sudo systemctl enable --now docker
server$ sudo usermod -aG docker "$USER"
server$ exit                                  # the group applies at next login
laptop$ ssh <host> 'id; docker compose version; docker run --rm hello-world'
```

`id` must list `docker`. The Makefile never runs `sudo docker`, so check this
before you go any further.

OpenSearch needs `vm.max_map_count >= 262144` (`make preflight` checks it):

```bash
server$ sysctl -n vm.max_map_count            # if it prints less than 262144:
server$ echo 'vm.max_map_count=262144' | sudo tee /etc/sysctl.d/99-opensearch.conf && sudo sysctl --system
```

**Snapshot the box here.** This is the pre-install baseline.

---

## 6. Code and secrets

The server talks to GitHub over **HTTPS with the PAT**. The repo tooling injects
the token on each call and never writes it to disk. **Don't** use
`git config credential.helper store`, because that saves the PAT in plain text
in `~/.git-credentials`. Instead, clone with the token supplied once on the
command line:

```bash
server$ git config --global user.name n3ppy-host
server$ git config --global user.email <bot noreply address>
server$ cd ~ && git clone https://github.com/<org>/n3ppy.git n3ppy   # paste the PAT when asked for the password
server$ cd ~/n3ppy && git checkout n3ppy
```

To pull by hand later, use the form that reads the token from `.env`:

```bash
server$ cd ~/n3ppy && set -a && . ./.env && set +a && \
  git -c "url.https://x-access-token:$GITHUB_PAT@github.com/.insteadOf=https://github.com/" pull --ff-only
```

The server tracks **`n3ppy`**, the deploy branch: whatever is on it on GitHub
is what the server runs (§11). Create it once, from the commit you deploy
first: `git push origin <commit>:refs/heads/n3ppy`.

Then copy the secrets over, once:

```bash
laptop$ grep '^TAILNET_IP=' .env             # must print the server's <tailscale-ip>
laptop$ scp .env <host>:~/n3ppy/.env
laptop$ ssh <host> 'chmod 600 ~/n3ppy/.env'
```

Keep tokens out of shell profiles (`~/.bashrc`, `~/.bash_profile`).
`.env` is the only place they belong.

`.env.search` and `.env.knowledge` hold optional settings. Both subsystems
run on defaults without them.

---

## 7. Deploy the stack

```bash
server$ cd ~/n3ppy
server$ make deploy          # preflight -> build (15-30 min) -> bootstrap -> up -> wait
```

What to expect:

- **`WARN host UID … != 1000`.** The containers run as uid 1000 and own
  `sandbox/`. If your admin user's UID differs, `bootstrap` and `fix-perms`
  use `sudo` to hand the directory over, so expect a password prompt. If `up`
  later fails with permission denied under `sandbox/`, run `make fix-perms`
  and then `make deploy` again. **Follow any `make fix-perms` with
  `make reborn-install`** (§11), because fix-perms resets the group on
  `sandbox/deploy`.
- **`bootstrap` onboards OpenClaw with `ANTHROPIC_API_KEY`**, storing it as
  the gateway's auth profile. To rotate the key, update `.env` and run
  `make api-key` (the stored profile wins over the env var).
- **The first `up` pulls about 4 GB of images plus the embedding model.**
  `make wait` gives everything 300 s. OpenSearch is the slow one.

```bash
server$ make ps              # n3ppy, n3ppy-health, n3ppy-search-shim, n3ppy-opensearch,
                             # n3ppy-ollama, n3ppy-knowledge Up (healthy); n3ppy-searxng Up
```

### Pair Slack

```bash
server$ make pair
```

This installs the Slack plugin and registers the channel, keeping the tokens
as environment references. It sets the channel policy to allowlist-only, with
no @-mention needed in `SLACK_CHANNEL_ID`, then restarts and prints the
status. Then check it by hand:

- Post a plain message (no mention) in the private channel. It must reply.
- Run `make restart`, wait 30 s and post again. It must reply **without
  re-pairing**.

### Initialise the agent workspace

```bash
server$ make workspace-init  # git init sandbox/workspace and push main to WORKSPACE_REPO
```

### Verify

```bash
server$ make verify          # ps, health 200/401/401, GitHub auth + approver identity, exec approvals
laptop$ curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $HEALTH_TOKEN" http://<tailscale-ip>:18790/health   # 200
```

---

## 8. Web search

```bash
server$ make search-config   # point OpenClaw's search provider at the failover shim, restart
server$ make verify-search   # searxng ok, X-Search-Provider: searxng, >= 3 results
```

[search/README.md](../search/README.md) covers the details and the Perplexity
fallback, which stays dormant until you add a key to `.env.search`.

---

## 9. Knowledge tier

```bash
server$ make knowledge-config     # register the MCP server, point memory search at ollama-local
server$ make verify-knowledge     # cluster green, embed dim 768, MCP tools, golden set
```

Then give it something to index. `repos-sync` clones every repo the agent's PAT
can reach, plus the harness itself, into `sandbox/workspace/repos/`. Indexing runs in the
background and takes 10–30 minutes on CPU:

```bash
server$ make repos-sync           # stack must be up; idempotent
server$ make knowledge-reindex    # all of repos/, or SOURCE=repos/n3ppy for one
server$ make knowledge-status     # poll until the job is done
```

---

## 10. Voice (optional)

This needs `ELEVENLABS_API_KEY` in `.env` and a `premade` voice ID. Skip it
and the agent stays text-only; nothing else changes.

```bash
server$ make voice-config VOICE_ID=<id>   # recreates the gateway container (~30 s offline)
server$ make verify-voice
```

---

## 11. The self-improvement loop

There are two branches. **`dev`** is the shared working branch: you, Claude
Code and the agent all commit to it, and the agent pushes to it freely.
**`n3ppy`** is the default branch and the deployed state: whatever is on it on
GitHub is what the server runs. Deploying means merging `dev` into `n3ppy`, and
that merge is your approval. The order is
**merge → build → health check → (roll back if unhealthy)**:

1. The agent pulls `dev`, commits its change and pushes `dev` (never forced:
   `sh ~/deploy/reborn push` rebases onto the latest `dev` first). When it wants
   the change live, it runs `sh ~/deploy/reborn deploy "why"`. That opens the PR
   from `dev` into `n3ppy` (or comments on the one already open) and posts it to
   Slack with the commits waiting to deploy: the agent's, yours and Claude
   Code's alike.
2. You review and merge it on GitHub, with **Create a merge commit** (not
   squash, or `dev` and `n3ppy` drift apart). You deploy your own work the same
   way: open the `dev` → `n3ppy` PR yourself and merge it.
3. A systemd timer on the host runs `deploy/runner.sh` every 60 s. It fetches
   `n3ppy`, and when the branch has moved past the commit it last deployed, it
   posts "deploying" to Slack and runs `deploy/reborn.sh`: check out the new
   commit, `make build up wait`, then `make health-gate` (`GET /health` must
   return 200).
4. Healthy: that commit is recorded as deployed, the agent's clone is synced,
   and Slack says it's back. Not healthy: the host **rolls back** to the last
   good commit the same way, and Slack says so with the failing log lines. The
   failed commit is not retried; the next move of `n3ppy` (a revert or a fix)
   deploys again. If the rollback fails too, Slack says the stack may be down.

Since the agent pushes to `dev` too, `git pull --rebase` before you push. To
drop a change before it deploys, revert it on `dev`.

After a rollback `n3ppy` is ahead of what's running, until you revert or fix
it. `make reborn-status` shows both. `make reborn` deploys the branch tip now,
without waiting for the timer, and retries a commit that failed before.

The runner's state lives in `deploy/.state/` on the host (gitignored, out of
the agent's reach): `deployed` is the commit running, `failed` the last one
that failed. On its first run the runner takes whatever the host has checked
out as deployed. The agent reads the outcome from `sandbox/deploy/status.json`.

### GitHub setup

Merging into `n3ppy` deploys, so what matters is who can move `n3ppy`:

1. **A bot account for the agent.** Create a separate GitHub account and give
   it **Write** access (not Admin) to `SELF_REPO`, `WORKSPACE_REPO` and any
   other repo it should work on. Its token depends on who owns those repos:
   - **Your personal account:** invite the bot as a collaborator, log in as the
     bot and accept the invitation, then create a **classic** PAT with `repo`
     scope. It reaches only the repos the bot is invited to. (Fine-grained PATs
     can't reach another user's repos.)
   - **An organisation:** a **fine-grained** PAT with the organisation as
     resource owner, limited to those repos, with Contents and Pull requests
     read/write.

   Put the token in `.env` as `GITHUB_PAT`, and the bot's noreply address
   (bot account → Settings → Emails) as `GIT_NOREPLY_EMAIL`. It must not be
   your own token: the agent's merges would then look like yours, to branch
   protection and to `REBORN_APPROVER` alike.
2. **Stop the bot moving `n3ppy`.** With Write access it can merge its own PR
   or push straight to the branch, and either would deploy. Use one or both:
   - **Branch protection** on `n3ppy`: require a pull request, and don't put
     the bot on the bypass list. Only you can then merge. On a free account
     this needs a public repo; GitHub Pro allows it on private repos. Leave
     `dev` open to pushes, since the agent works there, but a ruleset that
     blocks force pushes and deletion on `dev` keeps anyone's work from being
     overwritten.
   - **`REBORN_APPROVER=<your-github-login>`** in `.env`. Before deploying, the
     runner asks GitHub's repository activity API who made every move of
     `n3ppy` since the last deploy, and refuses (with a Slack message) unless
     all of them were yours. This works on a private repo with no branch
     protection; the branch can still be moved, but nothing you didn't move
     deploys. After a refusal, later merges stay blocked until you reset
     `n3ppy` to the running commit (`git push --force origin <commit>:n3ppy`)
     or, having reviewed what's on it, run `make reborn ACCEPT=1`.

   With neither, any push to `n3ppy` deploys, the bot's included.

### Install

```bash
server$ cd ~/n3ppy
server$ make reborn-install   # installs the agent's shim, renders the systemd units
server$ make up               # recreates n3ppy with the sandbox/deploy bind mount
server$ make repos-sync
server$ sudo cp deploy/.rendered/n3ppy-reborn.* /etc/systemd/system/
server$ sudo systemctl daemon-reload && sudo systemctl enable --now n3ppy-reborn.timer
```

Check the timer exists before you walk away. **Without those two `sudo` lines
nothing polls**, and merges never deploy:

```bash
server$ systemctl list-timers n3ppy-reborn.timer        # NEXT about a minute out
server$ ls -la sandbox/deploy                            # drwxrwsr-x, containing `reborn`
server$ make reborn-status                               # running == branch
```

Run `make verify-github`. It checks the PAT works, that it isn't yours, lists
the repos the bot can see, and reports whether `n3ppy` exists and is protected.

Tell the agent about the tool by adding this to its `workspace/TOOLS.md` (the
file is the agent's, so paste it in by hand):

```markdown
### Redeploying myself

- My harness is `repos/n3ppy`. I work on the `dev` branch, which my operator
  and Claude Code also commit to. `n3ppy` is what's deployed; I never commit
  or push to it.
- `sh ~/deploy/reborn pull` — ALWAYS before starting work: switches to `dev`
  and rebases onto the latest.
- Commit, then `sh ~/deploy/reborn push` — pulls and pushes `dev`. Don't
  `git push` yourself: plain pushes can't authenticate. If it reports a
  conflict, resolve it, `git add`, `git rebase --continue`, and push again.
  Never force-push.
- `sh ~/deploy/reborn deploy "why"` — when I want my changes live: pushes,
  opens (or updates) the PR from `dev` into `n3ppy`, and asks my operator in
  Slack. The "why" is for a reviewer.
- Nothing deploys until my operator merges the PR. When they do, my container
  is recreated within a minute; if the new version isn't healthy, the host
  rolls back. I read the verdict with `sh ~/deploy/reborn status`. After a
  rollback, I fix or revert the change on `dev` and ask to deploy again.
```

The shim is a copy: after any change to `deploy/agent-reborn.sh`, run
`make reborn-install` again.

When the runner misbehaves:

```bash
server$ systemctl status n3ppy-reborn.service --no-pager
server$ sudo journalctl -u n3ppy-reborn.service --since "1 hour ago"
server$ make reborn-status; tail -40 sandbox/deploy/last.log
```

---

## 12. Reboot test and audit

Do this once, after everything above. `restart: unless-stopped` and the
timer's `OnBootSec` are only proven by a real reboot:

```bash
server$ sudo reboot
laptop$ sleep 90; ssh <host> 'cd ~/n3ppy && make ps && systemctl is-active n3ppy-reborn.timer'
server$ make audit           # nothing on 0.0.0.0; 18789/18790 bound to the Tailscale IP
```

`make audit` fails on **any** world-facing listener, and that includes sshd
on `0.0.0.0:22`. Once you rely on Tailscale SSH alone, close 22 at the
provider and in ufw, and the audit passes.

---

## 13. Hardening checklist

- [ ] Port 22 closed at the provider firewall, with access over Tailscale SSH only.
- [ ] `ufw` enabled: deny incoming, allow `tailscale0`.
- [ ] No `credential.helper store`, no `~/.git-credentials`.
- [ ] No tokens in shell profiles. Secrets only in `~/n3ppy/.env`, mode 600.
- [ ] The agent's GitHub PAT belongs to its own bot account, with the Write
      role only and an expiry date you have noted.
- [ ] `n3ppy` is branch-protected (PR required, the bot not on the bypass
      list), or `REBORN_APPROVER` is set so only your moves deploy.
- [ ] A spend cap is set on the Anthropic key (and an ElevenLabs credit quota,
      if you use voice).
- [ ] Provider backups are on, and a snapshot was taken before the stack went in.

Before the PAT expires, regenerate it, update `.env` on the server and run
`make up`. (`make restart` keeps the containers' old environment, so the agent
would keep the dead token; `make up` recreates them with the new `.env`.) The
deploy runner reads `.env` on every run, so it picks the new token up by itself;
until then it stops fetching the moment the old token dies.
