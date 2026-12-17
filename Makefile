# n3ppy ops targets. Setup guide: docs/SETUP.md.
# `check`, `audit` and `prune` are meant for the server.
COMPOSE = docker compose

# Read a non-secret KEY=value from .env; `make X KEY=...` still wins.
dotenv = $(shell sed -n 's/^$(1)=//p' .env 2>/dev/null | tail -1)

# The agent's private Slack channel. The deploy runner posts there too.
SLACK_CHANNEL_ID ?= $(call dotenv,SLACK_CHANNEL_ID)

# Hard plugin allowlist (only listed plugins load). Shared by `pair` and `voice-config`.
PLUGIN_ALLOW = ["browser","canvas","device-pair","elevenlabs","file-transfer","memory-core","microsoft","ollama","phone-control","searxng","slack","talk-voice"]

# Load .env into a recipe's shell (compose reads it on its own).
ENV = set -a; . ./.env; set +a;

.PHONY: deploy preflight bootstrap auth-token api-key up down restart build wait logs stats ps \
        test test-health test-deploy \
        pair verify verify-health verify-github verify-approvals \
        search-config verify-search test-search \
        knowledge-config verify-knowledge test-knowledge test-golden \
        knowledge-reindex knowledge-status knowledge-snapshot knowledge-restore models-pull \
        voice-config verify-voice voice-off voice-on \
        workspace-init repos-sync reborn reborn-status reborn-install health-gate \
        fix-perms audit prune check

# ---------------------------------------------------------------------------
# Deploy — the three commands that matter: deploy, pair, verify
# ---------------------------------------------------------------------------

# Full first run. Safe to re-run; ~15–30 min the first time (source build).
deploy: preflight build bootstrap up wait
	@echo ""
	@echo "deploy: stack up and healthy. Next: make pair, make search-config, make knowledge-config"

# Fail before the 30-minute build rather than after it.
preflight:
	@test -f .env || { echo "preflight: FAIL .env missing — scp it from the laptop"; exit 1; }
	@perms=$$(stat -c '%a' .env 2>/dev/null || stat -f '%Lp' .env); \
	 test "$$perms" = "600" || { echo "preflight: FAIL .env is mode $$perms — chmod 600 .env"; exit 1; }
	@$(ENV) \
	 for v in SLACK_BOT_TOKEN SLACK_APP_TOKEN GITHUB_PAT \
	          OPENCLAW_GATEWAY_TOKEN HEALTH_TOKEN SEARXNG_SECRET TAILNET_IP; do \
	   test -n "$$(printenv "$$v")" || { echo "preflight: FAIL $$v is empty or unset in .env"; exit 1; }; \
	 done; \
	 test -n "$(WORKSPACE_REPO)" || { echo "preflight: FAIL set WORKSPACE_REPO=<owner>/<repo> in .env"; exit 1; }; \
	 test -n "$(SELF_REPO)" || { echo "preflight: FAIL set SELF_REPO=<owner>/<repo> in .env"; exit 1; }; \
	 { test -n "$$CLAUDE_CODE_OAUTH_TOKEN" || test -n "$$ANTHROPIC_API_KEY"; } \
	   || { echo "preflight: FAIL set CLAUDE_CODE_OAUTH_TOKEN (subscription) or ANTHROPIC_API_KEY in .env"; exit 1; }; \
	 case "$$TAILNET_IP" in \
	   0.0.0.0) echo "preflight: FAIL TAILNET_IP=0.0.0.0 — never bind the world"; exit 1;; \
	   *) echo "preflight: OK env complete, TAILNET_IP=$$TAILNET_IP";; \
	 esac
	@# Voice is optional: an absent key means text-only, never a failed deploy.
	@$(ENV) \
	 if [ -z "$$ELEVENLABS_API_KEY" ]; then \
	   echo "preflight: OK voice disabled (ELEVENLABS_API_KEY unset)"; \
	 elif [ "$$ELEVENLABS_API_KEY" = "__OPENCLAW_REDACTED__" ]; then \
	   echo "preflight: FAIL ELEVENLABS_API_KEY is the redaction sentinel, not a key — re-copy it from the ElevenLabs dashboard"; \
	   exit 1; \
	 else \
	   echo "preflight: OK voice enabled (ELEVENLABS_API_KEY set)"; \
	 fi
	@$(COMPOSE) config -q && echo "preflight: OK compose valid"
	@uid=$$(id -u); test "$$uid" = "1000" \
	  && echo "preflight: OK host UID 1000 matches container" \
	  || echo "preflight: WARN host UID $$uid != 1000 — run 'make fix-perms' after bootstrap"
	@# OpenSearch refuses to start below 262144. Linux only; Docker Desktop already satisfies it.
	@if [ "$$(uname -s)" = "Linux" ]; then \
	  mm=$$(sysctl -n vm.max_map_count 2>/dev/null || echo 0); \
	  if [ "$$mm" -lt 262144 ]; then \
	    echo "preflight: FAIL vm.max_map_count=$$mm (need >= 262144) — opensearch will not start."; \
	    echo "           echo 'vm.max_map_count=262144' | sudo tee /etc/sysctl.d/99-opensearch.conf && sudo sysctl --system"; \
	    exit 1; \
	  fi; \
	  echo "preflight: OK vm.max_map_count=$$mm"; \
	else \
	  echo "preflight: SKIP vm.max_map_count (not Linux — Docker Desktop's VM already satisfies it)"; \
	fi

# One-time: write the initial OpenClaw config (the gateway won't start without it).
# Secrets are stored as env-var references. Skips if a config exists, so a live
# pairing is never clobbered; falls back to sudo because .openclaw is mode 700 uid 1000.
bootstrap:
	@if [ -f sandbox/.openclaw/openclaw.json ] || sudo test -f sandbox/.openclaw/openclaw.json; then \
	  echo "bootstrap: config already present, skipping"; exit 0; fi; \
	mkdir -p sandbox/.openclaw sandbox/workspace sandbox/.openclaw-auth; \
	if [ "$$(id -u)" != "1000" ]; then sudo chown -R 1000:1000 sandbox; fi; \
	$(COMPOSE) run --rm --no-deps --entrypoint sh n3ppy -c 'if [ -n "$$CLAUDE_CODE_OAUTH_TOKEN" ]; then set -- --auth-choice skip; else set -- --auth-choice apiKey --anthropic-api-key "$$ANTHROPIC_API_KEY"; fi; node openclaw.mjs onboard --non-interactive --accept-risk --mode local --no-install-daemon "$$@" --gateway-auth token --gateway-token-ref-env OPENCLAW_GATEWAY_TOKEN --gateway-bind lan --gateway-port 18789 --skip-channels --skip-health' && \
	$(COMPOSE) run --rm --no-deps n3ppy node openclaw.mjs config set --batch-json '[{"path":"gateway.mode","value":"local"},{"path":"gateway.bind","value":"lan"}]' && \
	{ ls -l sandbox/.openclaw/openclaw.json 2>/dev/null || sudo ls -l sandbox/.openclaw/openclaw.json; } && \
	{ $(ENV) test -z "$$CLAUDE_CODE_OAUTH_TOKEN" || $(MAKE) auth-token; }

# Store ANTHROPIC_API_KEY from .env as the anthropic:default profile. The stored
# profile wins over the env var, so run this after changing the key. The key is
# piped on stdin, never in argv; the gateway is stopped for the write (lock).
api-key:
	@$(ENV) test -n "$$ANTHROPIC_API_KEY" \
	  || { echo "api-key: FAIL ANTHROPIC_API_KEY empty or unset in .env"; exit 1; }
	@was_up=$$($(COMPOSE) ps -q n3ppy); \
	if [ -n "$$was_up" ]; then echo "api-key: stopping n3ppy (gateway holds the auth store lock)"; $(COMPOSE) stop n3ppy; fi; \
	$(COMPOSE) run --rm --no-deps --entrypoint sh n3ppy -c 'printf %s "$$ANTHROPIC_API_KEY" | node openclaw.mjs models auth paste-api-key --provider anthropic --profile-id anthropic:default' >/dev/null; \
	rc=$$?; \
	if [ -n "$$was_up" ]; then $(COMPOSE) start n3ppy; fi; \
	test "$$rc" = "0" && echo "api-key: ANTHROPIC_API_KEY stored as anthropic:default." || exit "$$rc"

# Store CLAUDE_CODE_OAUTH_TOKEN as the anthropic auth profile and pin the model.
# The gateway locks the auth store, so n3ppy is stopped for the write.
auth-token:
	@$(ENV) test -n "$$CLAUDE_CODE_OAUTH_TOKEN" \
	  || { echo "auth-token: FAIL CLAUDE_CODE_OAUTH_TOKEN empty or unset in .env"; exit 1; }
	@was_up=$$($(COMPOSE) ps -q n3ppy); \
	if [ -n "$$was_up" ]; then echo "auth-token: stopping n3ppy (gateway holds the auth store lock)"; $(COMPOSE) stop n3ppy; fi; \
	$(COMPOSE) run --rm --no-deps --entrypoint sh n3ppy -c 'printf %s "$$CLAUDE_CODE_OAUTH_TOKEN" | node openclaw.mjs models auth paste-token --provider anthropic --profile-id anthropic:manual --expires-in 365d' && \
	$(COMPOSE) run --rm --no-deps n3ppy node openclaw.mjs models auth order set --provider anthropic anthropic:manual && \
	$(COMPOSE) run --rm --no-deps n3ppy node openclaw.mjs config set --batch-json '[{"path":"agents.defaults.model.primary","value":"anthropic/claude-opus-4-8"}]'; \
	rc=$$?; \
	if [ -n "$$was_up" ]; then $(COMPOSE) start n3ppy; fi; \
	test "$$rc" = "0" && echo "auth-token: subscription token stored and pinned." || exit "$$rc"

# Slack pairing: install the plugin, register the channel with env-var tokens,
# allowlist-only policy, no @-mention needed in SLACK_CHANNEL_ID.
pair:
	@test -n "$(SLACK_CHANNEL_ID)" || { echo "pair: FAIL set SLACK_CHANNEL_ID in .env (Slack: channel details -> About -> Channel ID)"; exit 1; }
	$(COMPOSE) exec n3ppy node openclaw.mjs plugins install @openclaw/slack --pin --force
	$(COMPOSE) exec n3ppy node openclaw.mjs channels add --channel slack --use-env
	$(COMPOSE) exec n3ppy node openclaw.mjs config set plugins.entries.slack.enabled true
	$(COMPOSE) exec n3ppy node openclaw.mjs config set plugins.allow '$(PLUGIN_ALLOW)'
	$(COMPOSE) exec n3ppy node openclaw.mjs config set --batch-json '[{"path":"channels.slack.groupPolicy","value":"allowlist"},{"path":"channels.slack.channels.$(SLACK_CHANNEL_ID).enabled","value":true},{"path":"channels.slack.channels.$(SLACK_CHANNEL_ID).requireMention","value":false}]'
	$(COMPOSE) restart n3ppy
	@sleep 20
	$(COMPOSE) exec n3ppy node openclaw.mjs channels status
	$(COMPOSE) exec n3ppy node openclaw.mjs config get channels
	@echo ""
	@echo "pair: expect Slack connected and env references (not token values) above."
	@echo "      Now send a plain message (no @-mention) in the private channel"
	@echo "      and confirm a reply — requireMention is off for $(SLACK_CHANNEL_ID)."

# Everything provable without a human in Slack.
verify: ps verify-health verify-github verify-approvals
	@echo ""
	@echo "verify: done. Human-only checks left: Slack round-trip, restart survival, reboot."

verify-health:
	@$(ENV) \
	 echo "health with token:    $$(curl -s --max-time 10 -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $$HEALTH_TOKEN" http://$$TAILNET_IP:18790/health)  (want 200)"; \
	 echo "health without token: $$(curl -s --max-time 10 -o /dev/null -w '%{http_code}' http://$$TAILNET_IP:18790/health)  (want 401)"; \
	 echo "health wrong token:   $$(curl -s --max-time 10 -o /dev/null -w '%{http_code}' -H "Authorization: Bearer nope" http://$$TAILNET_IP:18790/health)  (want 401)"; \
	 echo "body: $$(curl -s --max-time 10 -H "Authorization: Bearer $$HEALTH_TOKEN" http://$$TAILNET_IP:18790/health)"

verify-github:
	@$(ENV) \
	 echo "github repos visible to the PAT:"; \
	 curl -s --max-time 15 -H "Authorization: Bearer $$GITHUB_PAT" "https://api.github.com/user/repos?per_page=100" \
	   | grep -o '"full_name": *"[^"]*"' || echo "  FAIL none listed — check the PAT's repository access"; \
	 $(COMPOSE) exec -T n3ppy sh -c "git ls-remote https://x-access-token:\$$GITHUB_PAT@github.com/$(WORKSPACE_REPO).git" >/dev/null \
	   && echo "github push auth: OK" || echo "github push auth: FAIL"; \
	 who=$$(curl -s --max-time 15 -H "Authorization: Bearer $$GITHUB_PAT" https://api.github.com/user \
	   | python3 -c 'import json,sys; print(json.load(sys.stdin).get("login",""))' 2>/dev/null); \
	 if [ -n "$$REBORN_APPROVER" ] && [ "$$(echo "$$who" | tr A-Z a-z)" = "$$(echo "$$REBORN_APPROVER" | tr A-Z a-z)" ]; then \
	   echo "agent identity: FAIL GITHUB_PAT belongs to $$who, the approver — the agent needs its own GitHub account (docs/SETUP.md §11)"; \
	 else echo "agent identity: OK agent is $${who:-<unknown>}$${REBORN_APPROVER:+, approver is $$REBORN_APPROVER}"; fi; \
	 br=$$(curl -s --max-time 15 -H "Authorization: Bearer $$GITHUB_PAT" "https://api.github.com/repos/$(SELF_REPO)/branches/$(DEPLOY_BRANCH)" \
	   | python3 -c 'import json,sys; d=json.load(sys.stdin); print("missing" if "name" not in d else ("on" if d.get("protected") else "off"))' 2>/dev/null); \
	 case "$$br" in \
	   on)  echo "deploy branch: OK $(SELF_REPO)@$(DEPLOY_BRANCH) exists and is protected";; \
	   off) if [ -n "$$REBORN_APPROVER" ]; then echo "deploy branch: OK $(SELF_REPO)@$(DEPLOY_BRANCH) exists; not protected, but only $$REBORN_APPROVER's moves deploy"; \
	        else echo "deploy branch: WARN $(SELF_REPO)@$(DEPLOY_BRANCH) is not protected and REBORN_APPROVER is unset — the agent could deploy its own changes (docs/SETUP.md §11)"; fi;; \
	   *)   echo "deploy branch: FAIL $(SELF_REPO)@$(DEPLOY_BRANCH) not found — create it: git push origin <commit>:refs/heads/$(DEPLOY_BRANCH)";; \
	 esac; \
	 curl -s --max-time 15 -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $$GITHUB_PAT" "https://api.github.com/repos/$(SELF_REPO)/branches/$(WORK_BRANCH)" | grep -q 200 \
	   && echo "work branch: OK $(SELF_REPO)@$(WORK_BRANCH) exists" \
	   || echo "work branch: FAIL $(SELF_REPO)@$(WORK_BRANCH) not found — create it: git push origin $(DEPLOY_BRANCH):refs/heads/$(WORK_BRANCH)"

# Must be ON for the first 30 days (§6). Read the live snapshot, not the config.
verify-approvals:
	$(COMPOSE) exec n3ppy node openclaw.mjs approvals get

# ---------------------------------------------------------------------------
# Web search — SearXNG behind the failover shim (search/README.md)
# ---------------------------------------------------------------------------

# One-time: install OpenClaw's SearXNG plugin (not bundled in the image), point
# it at the shim (never SearXNG directly, which loses failover) and pin the
# provider so no API-keyed provider can take over.
search-config:
	$(COMPOSE) exec n3ppy node openclaw.mjs plugins install @openclaw/searxng-plugin --pin --force
	$(COMPOSE) exec n3ppy node openclaw.mjs config set plugins.allow '$(PLUGIN_ALLOW)'
	$(COMPOSE) exec n3ppy node openclaw.mjs config set --batch-json '[{"path":"plugins.entries.searxng.enabled","value":true},{"path":"plugins.entries.searxng.config.webSearch.baseUrl","value":"http://search-shim:8080"},{"path":"tools.web.search.enabled","value":true},{"path":"tools.web.search.provider","value":"searxng"},{"path":"tools.web.search.maxResults","value":8},{"path":"tools.web.search.timeoutSeconds","value":30},{"path":"tools.web.search.cacheTtlMinutes","value":15}]'
	$(COMPOSE) restart n3ppy
	@echo ""
	@echo "search-config: provider pinned to searxng via the shim. Next: make verify-search"

# Shim health, a live search with its provider header, and SearXNG's JSON
# output check (a 403 means `formats:` lacks json).
verify-search:
	@echo "shim healthz: $$(curl -s --max-time 10 http://127.0.0.1:18791/healthz)  (want searxng: ok)"
	@resp=$$(curl -s --max-time 30 -D - 'http://127.0.0.1:18791/search?q=openclaw+web+search&format=json'); \
	 provider=$$(printf '%s' "$$resp" | grep -i '^x-search-provider:' | tr -d '\r'); \
	 results=$$(printf '%s' "$$resp" | tail -1 | grep -o '"url"' | wc -l | tr -d ' '); \
	 echo "search: $${provider:-NO PROVIDER HEADER}, $$results results  (want searxng and >= 3)"
	@$(COMPOSE) exec -T n3ppy node openclaw.mjs plugins list --json 2>/dev/null \
	  | python3 -c 'import json,sys; t=sys.stdin.read(); m={p["id"]:p for p in json.loads(t[t.index("{"):])["plugins"]}; p=m.get("searxng",{}); print("agent searxng plugin: enabled=" + str(p.get("enabled")) + " status=" + str(p.get("status")) + "  (want True / loaded; else make search-config)")' \
	  || echo "agent searxng plugin: could not read the plugin list — is the gateway up?"
	@$(COMPOSE) exec -T search-shim python -c "import urllib.request; r = urllib.request.urlopen('http://searxng:8080/search?q=connectivity+check&format=json', timeout=20); print('direct searxng format=json:', r.status, ' (want 200; 403 means settings.yml formats: lacks json)')"

# Every offline unit suite, each in a throwaway container. No secrets, no stack.
test: test-health test-deploy test-search test-knowledge

test-health:
	docker run --rm -v "$$(pwd)/health:/srv:ro" -w /srv python:3.13-slim \
	  sh -c 'pip install -q --root-user-action=ignore -r requirements.txt pytest && python -m pytest -q -p no:cacheprovider'

# The who-moved decision; the runner end to end against a throwaway git remote
# with a stub Makefile (deploy, failure + rollback, skip, refusal); and the
# agent's reborn command (pull/push on a shared dev, conflicts, no force push).
test-deploy:
	docker run --rm -v "$$(pwd)/deploy:/srv:ro" -w /srv python:3.13-slim \
	  sh -c 'pip install -q --root-user-action=ignore pytest && python -m pytest -q -p no:cacheprovider test_who_moved.py'
	docker run --rm -v "$$(pwd)/deploy:/srv:ro" -w /srv python:3.13-slim \
	  sh -c 'apt-get -qq update >/dev/null && apt-get -qq install -y git make >/dev/null && bash test_runner.sh && bash test_agent_reborn.sh'

# Shim unit tests: fallback triggers, cost guardrails, mocked Perplexity.
test-search:
	docker run --rm -v "$$(pwd)/search/shim:/srv:ro" -w /srv python:3.13-slim \
	  sh -c 'pip install -q --root-user-action=ignore httpx==0.28.1 pytest && python -m pytest -q -p no:cacheprovider'

# ---------------------------------------------------------------------------
# Knowledge tier — OpenSearch + Ollama (wikis/OPENSEARCH-SPEC.md)
# ---------------------------------------------------------------------------

# Sidecar unit tests, OpenSearch and Ollama mocked. The live-only golden set
# self-skips here and runs in verify-knowledge.
test-knowledge:
	docker run --rm -v "$$(pwd)/knowledge/sidecar:/srv:ro" -w /srv python:3.13-slim \
	  sh -c 'pip install -q --root-user-action=ignore -r requirements.txt -r requirements-dev.txt && python -m pytest -q -p no:cacheprovider'

# One-time: register the knowledge MCP server and point OpenClaw's memory search
# at Ollama. Both baseUrl settings are required: the provider one names it, the
# memorySearch.remote one is what actually gets dialled.
# OC can be overridden to run without the gateway up, e.g.
#   OC="docker compose run --rm --no-deps n3ppy node openclaw.mjs"
OC ?= $(COMPOSE) exec n3ppy node openclaw.mjs

knowledge-config:
	$(OC) mcp set knowledge '{"url":"http://knowledge:8080/mcp","transport":"streamable-http","timeout":120,"connectTimeout":5}'
	$(OC) config set --batch-json '[{"path":"models.providers.ollama-local","value":{"api":"ollama","baseUrl":"http://ollama:11434","apiKey":"ollama-local","models":[{"id":"$(EMBED_MODEL)","name":"Embeddings"}]}},{"path":"plugins.entries.ollama.enabled","value":true},{"path":"agents.defaults.memorySearch","value":{"provider":"ollama-local","model":"$(EMBED_MODEL)","fallback":"none","remote":{"baseUrl":"http://ollama:11434"}}}]'
	@if [ -n "$$($(COMPOSE) ps -q n3ppy 2>/dev/null)" ]; then \
	  echo "knowledge-config: restarting n3ppy to apply config"; \
	  $(COMPOSE) restart n3ppy && sleep 20; \
	else \
	  echo "knowledge-config: n3ppy not running — config written, restart skipped"; \
	fi
	-$(OC) mcp doctor --probe
	-$(OC) memory index --force
	@echo ""
	@echo "knowledge-config: MCP registered, memory search on ollama-local. Next: make verify-knowledge"
	@echo "  Direct access needs no config: the agent reaches http://opensearch:9200"
	@echo "  and http://ollama:11434 over the compose network."

EMBED_MODEL ?= nomic-embed-text

# Everything provable without Slack. Each check prints what it got and wanted.
verify-knowledge:
	@echo "== cluster =="
	@curl -s --max-time 10 127.0.0.1:18793/_cluster/health \
	  | python3 -c 'import json,sys; d=json.load(sys.stdin); print("  status=" + d["status"] + "  (want green)")'
	@echo "== sidecar =="
	@curl -s --max-time 10 127.0.0.1:18792/healthz \
	  | python3 -c 'import json,sys; d=json.load(sys.stdin); print("  status=" + d["status"] + " opensearch=" + str(d["opensearch"]["reachable"]) + " ollama=" + str(d["ollama"]["reachable"]) + " model=" + d["embed_model"])'
	@echo "== embed smoke =="
	@curl -s --max-time 300 -XPOST 127.0.0.1:18794/api/embed -H "Content-Type: application/json" \
	  -d "{\"model\":\"$(EMBED_MODEL)\",\"input\":[\"smoke\"]}" \
	  | python3 -c 'import json,sys; print("  dim=" + str(len(json.load(sys.stdin)["embeddings"][0])) + "  (want 768)")'
	@echo "== snapshot repo =="
	@curl -s --max-time 10 -o /dev/null -w "  http=%{http_code}  (want 200)\n" 127.0.0.1:18793/_snapshot/n3ppy
	@echo "== search round-trip =="
	@curl -s --max-time 120 -XPOST 127.0.0.1:18792/search -H "Content-Type: application/json" \
	  -d "{\"query\":\"where is the web search provider pinned\",\"k\":5}" \
	  | python3 -c 'import json,sys; d=json.load(sys.stdin); print("  hits=" + str(len(d["hits"])) + " degraded=" + str(d.get("degraded","no"))); [print("    " + h["path"]) for h in d["hits"][:3]]'
	@echo "== mcp tools (needs the gateway) =="
	@-$(OC) mcp probe knowledge 2>&1 | grep -v "Container n3ppy" | tail -4
	@echo "== memory search provider =="
	@-$(OC) memory status --deep 2>&1 | grep -iE "^Provider:|^Model:|^Indexed:|^Embeddings" | head -4
	@echo "== direct access from the agent own container =="
	@if [ -n "$$($(COMPOSE) ps -q n3ppy 2>/dev/null)" ]; then \
	  $(COMPOSE) exec -T n3ppy sh -c 'curl -sf http://opensearch:9200 >/dev/null && echo "  opensearch: reachable" || echo "  opensearch: FAIL"'; \
	  $(COMPOSE) exec -T n3ppy sh -c 'curl -sf http://ollama:11434/api/tags >/dev/null && echo "  ollama: reachable" || echo "  ollama: FAIL"'; \
	else \
	  echo "  gateway not running - start it with make up"; \
	fi
	@echo "== golden set =="
	@$(MAKE) --no-print-directory test-golden

# Retrieval quality gate. Live-only: needs a populated index.
test-golden:
	@docker run --rm --network n3ppy_default -v "$$(pwd)/knowledge/sidecar:/srv:ro" -w /srv \
	  -e KNOWLEDGE_URL=http://knowledge:8080 python:3.13-slim \
	  sh -c 'pip install -q --root-user-action=ignore httpx==0.28.1 pytest && python -m pytest -q -p no:cacheprovider test_golden.py' \
	  || echo "  golden set FAILED — read the reason above. An EMPTY index means index something first (make knowledge-reindex); a low score with a populated index means tune HYBRID_WEIGHTS, never the threshold."

# Index every root, or SOURCE=... FRESH=1 builds a new index and swaps the
# alias: the only correct way to change the embedding model.
knowledge-reindex:
	@if [ -n "$(FRESH)" ]; then \
	  echo "knowledge-reindex: FRESH — building a new index generation"; \
	  curl -s -XDELETE 127.0.0.1:18793/n3ppy-knowledge-v1 >/dev/null; \
	  $(COMPOSE) restart knowledge >/dev/null && sleep 8; \
	fi
	@target="$(if $(SOURCE),$(SOURCE),repos)"; \
	 echo "knowledge-reindex: indexing $$target"; \
	 curl -s --max-time 30 -XPOST 127.0.0.1:18792/index -H 'Content-Type: application/json' \
	   -d "{\"path\":\"$$target\"}" | python3 -m json.tool
	@echo "poll with: make knowledge-status"

knowledge-status:
	@curl -s --max-time 30 127.0.0.1:18792/status | python3 -c 'import json,sys; \
d = json.load(sys.stdin); \
print("model:    ", d.get("embed_model")); \
print("total:    ", d.get("total")); \
print("sources:  ", d.get("by_source")); \
print("kinds:    ", d.get("by_kind")); \
print("indices:  ", ", ".join(i["index"] + "(" + str(i["docs"]) + ")" for i in d.get("indices", []))); \
print("snapshots:", ", ".join(s["snapshot"] for s in d.get("snapshots", [])) or "none"); \
print("jobs:"); \
[print("   ", j["id"], j["state"], j.get("source",""), j.get("counts") or j.get("progress") or "") for j in d.get("jobs", [])[:5]]'

# Weekly. Backs up the agent's agent-* indices; the curated index rebuilds itself.
knowledge-snapshot:
	@curl -s --max-time 300 -XPOST 127.0.0.1:18792/snapshot -H 'Content-Type: application/json' -d '{}' \
	  | python3 -m json.tool

knowledge-restore:
	@test -n "$(SNAP)" || { echo "usage: make knowledge-restore SNAP=<name> [INDICES=agent-*]"; \
	  echo "available:"; curl -s 127.0.0.1:18793/_cat/snapshots/n3ppy; exit 1; }
	@indices="$(if $(INDICES),$(INDICES),agent-*)"; \
	 echo "restore $(SNAP) -> $$indices"; \
	 echo "This CLOSES then replaces those indices. Ctrl-C to abort."; \
	 read -r _ignored; \
	 curl -s -XPOST "127.0.0.1:18793/$$indices/_close" >/dev/null 2>&1; \
	 curl -s --max-time 300 -XPOST "127.0.0.1:18793/_snapshot/n3ppy/$(SNAP)/_restore?wait_for_completion=true" \
	   -H 'Content-Type: application/json' -d "{\"indices\":\"$$indices\",\"include_global_state\":false}" \
	   | python3 -m json.tool

# Re-pull the embedding model. A model change also needs knowledge-reindex FRESH=1.
models-pull:
	$(COMPOSE) run --rm --no-deps --entrypoint sh ollama-pull -c 'ollama pull $(EMBED_MODEL)'

# Initialise the agent workspace as its own repo and push it to WORKSPACE_REPO.
# Runs in the container (the workspace is mode 700, uid 1000); the PAT is
# passed per push, never written to .git/config. Needs the stack up.
workspace-init:
	@$(COMPOSE) exec -T n3ppy sh -c '\
	 test -n "$$GIT_NOREPLY_EMAIL" || { echo "workspace-init: FAIL set GIT_NOREPLY_EMAIL in .env (your github noreply address)"; exit 1; }; \
	 test -n "$(WORKSPACE_REPO)" || { echo "workspace-init: FAIL set WORKSPACE_REPO=<owner>/<repo> in .env"; exit 1; }; \
	 cd "$$OPENCLAW_WORKSPACE_DIR" && \
	 { [ -d .git ] || git init -b main; } && \
	 git config user.name "n3ppy" && \
	 git config user.email "$$GIT_NOREPLY_EMAIL" && \
	 { git remote add origin "https://github.com/$(WORKSPACE_REPO).git" 2>/dev/null || \
	   git remote set-url origin "https://github.com/$(WORKSPACE_REPO).git"; } && \
	 git add -A && \
	 { git diff --cached --quiet && git rev-parse HEAD >/dev/null 2>&1 || git commit -q --allow-empty -m "chore: init workspace"; } && \
	 git branch -M main && \
	 git push -q "https://x-access-token:$$GITHUB_PAT@github.com/$(WORKSPACE_REPO).git" main && \
	 git config branch.main.remote origin && \
	 git config branch.main.merge refs/heads/main && \
	 echo "workspace-init: pushed to $(WORKSPACE_REPO)"'

# ---------------------------------------------------------------------------
# Self-modification — the agent edits n3ppy and redeploys it (docs/SETUP.md §11)
# ---------------------------------------------------------------------------

# The two repos, as owner/name on any account (personal or organisation):
# SELF_REPO is the harness the agent improves, WORKSPACE_REPO holds its
# workspace. An older .env with only ORG=<org> still works.
LEGACY_ORG = $(call dotenv,ORG)
SELF_REPO ?= $(or $(call dotenv,SELF_REPO),$(if $(LEGACY_ORG),$(LEGACY_ORG)/n3ppy))
WORKSPACE_REPO ?= $(or $(call dotenv,WORKSPACE_REPO),$(if $(LEGACY_ORG),$(LEGACY_ORG)/sandbox))
SELF_DIR = $(notdir $(SELF_REPO))

# Must match the n3ppy image in docker-compose.yml; used by reborn-install.
AGENT_IMAGE ?= n3ppy-openclaw:v2026.7.1

# The deploy branch: whatever is on it on GitHub is what the server runs. The
# runner deploys it whenever it moves, and every reborn PR targets it.
DEPLOY_BRANCH ?= $(or $(call dotenv,DEPLOY_BRANCH),n3ppy)
# The shared working branch: you, Claude Code and the agent all commit there;
# the agent pushes to it freely and asks to deploy it with a PR into DEPLOY_BRANCH.
WORK_BRANCH ?= $(or $(call dotenv,WORK_BRANCH),dev)

# Clone or fast-forward every repo the agent's PAT can reach, plus $(SELF_REPO),
# into its workspace. Idempotent and cheap; runs container-side.
repos-sync:
	@$(COMPOSE) exec -T n3ppy sh -s $(SELF_REPO) $(WORK_BRANCH) < deploy/repos-sync.sh

# Deploy the tip of $(DEPLOY_BRANCH) now, instead of waiting for the timer, even
# if that commit failed before. ACCEPT=1 also skips the REBORN_APPROVER check,
# for a tip someone else moved that you have reviewed and want. Host only: `make up` recreates the agent's
# container. Same path as the timer: deploy/runner.sh, rollback included.
reborn:
	@DEPLOY_BRANCH=$(DEPLOY_BRANCH) deploy/runner.sh --now $(if $(ACCEPT),--accept)

# What's running, what the branch says, and what failed.
reborn-status:
	@echo "running:  $$(cat deploy/.state/deployed 2>/dev/null || echo '<no deploy yet>')"
	@echo "branch:   $$(git rev-parse -q --verify refs/remotes/origin/$(DEPLOY_BRANCH) || echo '<not fetched>')  (origin/$(DEPLOY_BRANCH) as of the last fetch)"
	@echo "failed:   $$(cat deploy/.state/failed 2>/dev/null || echo '-')"
	@python3 -c 'import json; s=json.load(open("sandbox/deploy/status.json")); print("last run:", s["result"], s["tip"][:7], s["subject"], "—", s["finished_at"])' 2>/dev/null || true

# The gate every deploy must pass: an authenticated GET /health returns 200.
# Retries briefly, because `make wait` can return a moment before it settles.
health-gate:
	@$(ENV) i=0; while [ $$i -lt 6 ]; do \
	   code=$$(curl -s --max-time 10 -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $$HEALTH_TOKEN" "http://$$TAILNET_IP:18790/health"); \
	   [ "$$code" = "200" ] && { echo "health-gate: OK /health returned 200"; exit 0; }; \
	   i=$$((i+1)); sleep 5; \
	 done; echo "health-gate: FAIL /health returned $$code (want 200)"; exit 1

# One-time on the server: install the agent's shim into sandbox/deploy and
# render the systemd units. Prints the sudo commands instead of running them.
reborn-install:
	@mkdir -p deploy/.rendered
	@sed -e 's#__SELF_DIR__#$(SELF_DIR)#g' -e 's#__DEPLOY_BRANCH__#$(DEPLOY_BRANCH)#g' -e 's#__WORK_BRANCH__#$(WORK_BRANCH)#g' \
	   deploy/agent-reborn.sh > deploy/.rendered/reborn
	@chmod 755 deploy/.rendered/reborn
	@sed -e 's#__N3PPY_ROOT__#$(CURDIR)#g' -e 's#__N3PPY_USER__#$(shell id -un)#g' \
	   deploy/n3ppy-reborn.service > deploy/.rendered/n3ppy-reborn.service
	@cp deploy/n3ppy-reborn.timer deploy/.rendered/n3ppy-reborn.timer
	@# sandbox/deploy is shared: the container (uid 1000) writes requests, the host
	@# runner renames them and writes status files. So: owned by 1000, group = host
	@# user, setgid 2775, not recursive. If the host UID isn't 1000, a throwaway root
	@# container does this instead of sudo.
	@if [ "$$(id -u)" = "1000" ]; then \
	   mkdir -p sandbox/deploy && chmod 2775 sandbox/deploy \
	     && install -m 755 deploy/.rendered/reborn sandbox/deploy/reborn; \
	 else \
	   docker run --rm -u 0 \
	     -v "$(CURDIR)/sandbox:/s" -v "$(CURDIR)/deploy/.rendered:/r:ro" \
	     $(AGENT_IMAGE) sh -c 'mkdir -p /s/deploy \
	       && install -m 755 /r/reborn /s/deploy/reborn \
	       && chown 1000:$(shell id -g) /s/deploy /s/deploy/reborn \
	       && chmod 2775 /s/deploy' >/dev/null; \
	 fi
	@echo "reborn-install: shim installed (agent sees ~/deploy/reborn -> repos/$(SELF_DIR), works on $(WORK_BRANCH), deploys via PR into $(DEPLOY_BRANCH))"
	@echo "reborn-install: units rendered. Install them with:"
	@echo "    sudo cp deploy/.rendered/n3ppy-reborn.* /etc/systemd/system/"
	@echo "    sudo systemctl daemon-reload && sudo systemctl enable --now n3ppy-reborn.timer"

# ---------------------------------------------------------------------------
# Voice — ElevenLabs text-to-speech on the gateway (optional)
# ---------------------------------------------------------------------------

# ElevenLabs voice ID, read from .env; `make voice-config VOICE_ID=...` wins.
VOICE_ID ?= $(shell sed -n 's/^VOICE_ID=//p' .env 2>/dev/null | tail -1)
TTS_MODEL ?= eleven_flash_v2_5
# Max characters per synthesis. Must stay above the 1500-char summary target.
TTS_MAX_CHARS ?= 1800
# MP3 streaming, which the iOS client is verified against.
TALK_OUTPUT_FORMAT ?= mp3_44100_128

# One-time: select ElevenLabs for both chat replies (messages.tts) and phone Talk
# mode (talk). Both blocks are needed, or Talk silently uses the device voice.
# The key stays in the environment, never in the config. auto=inbound speaks only
# when spoken to. OC can be overridden as for knowledge-config.
voice-config:
	@test -n "$(VOICE_ID)" || { \
	  echo "voice-config: FAIL VOICE_ID is empty."; \
	  echo "  Pick a premade voice at elevenlabs.io/app/voice-library, then:"; \
	  echo "  make voice-config VOICE_ID=<elevenlabs voice id>"; \
	  exit 1; }
	$(OC) config set plugins.allow '$(PLUGIN_ALLOW)'
	$(OC) config set --batch-json '[{"path":"plugins.entries.elevenlabs.enabled","value":true},{"path":"plugins.entries.microsoft.enabled","value":true},{"path":"messages.tts.auto","value":"inbound"},{"path":"messages.tts.provider","value":"elevenlabs"},{"path":"messages.tts.providers.elevenlabs.model","value":"$(TTS_MODEL)"},{"path":"messages.tts.providers.elevenlabs.speakerVoiceId","value":"$(VOICE_ID)"},{"path":"messages.tts.maxTextLength","value":$(TTS_MAX_CHARS)},{"path":"talk.provider","value":"elevenlabs"},{"path":"talk.providers.elevenlabs.voiceId","value":"$(VOICE_ID)"},{"path":"talk.providers.elevenlabs.modelId","value":"$(TTS_MODEL)"},{"path":"talk.providers.elevenlabs.outputFormat","value":"$(TALK_OUTPUT_FORMAT)"},{"path":"talk.providers.system","value":{}}]'
	@# Refresh the plugin registry after an allowlist change.
	-$(OC) plugins registry --refresh
	@# A new env var needs a new container; a restart keeps the old environment.
	@if [ -n "$$($(COMPOSE) ps -q n3ppy 2>/dev/null)" ]; then \
	  echo "voice-config: recreating n3ppy (a new env var needs a new container, not a restart)"; \
	  $(COMPOSE) up -d --force-recreate n3ppy && sleep 20; \
	else \
	  echo "voice-config: n3ppy not running — config written, recreate skipped"; \
	fi
	@echo ""
	@echo "voice-config: provider=elevenlabs model=$(TTS_MODEL) voice=$(VOICE_ID) auto=inbound. Next: make verify-voice"

# Checks that need neither Slack nor the phone. The key is never printed beyond
# six characters. Voice listing and credits SKIP on a TTS-only key; synthesis
# proves the key either way.
verify-voice:
	@echo "== key reaches the gateway process =="
	@if [ -n "$$($(COMPOSE) ps -q n3ppy 2>/dev/null)" ]; then \
	  $(COMPOSE) exec -T n3ppy sh -c 'if [ -n "$$ELEVENLABS_API_KEY" ]; then \
	      echo "  ELEVENLABS_API_KEY=$$(printf %.6s "$$ELEVENLABS_API_KEY")...  (want a key, not empty)"; \
	    else \
	      echo "  FAIL empty inside the container. A new env var needs a new container:"; \
	      echo "       docker compose up -d --force-recreate n3ppy"; \
	    fi'; \
	else \
	  echo "  gateway not running - start it with make up"; \
	fi
	@echo "== plugins loaded (hard allowlist) =="
	@-$(OC) plugins list --json 2>/dev/null \
	  | python3 -c 'import json,sys; t=sys.stdin.read(); d=json.loads(t[t.index("{"):])["plugins"]; m={p["id"]:p for p in d}; print("  " + str(sum(1 for p in d if p.get("enabled"))) + " of " + str(len(d)) + " plugins enabled by the allowlist"); [print("  " + i + ": enabled=" + str(m.get(i,{}).get("enabled")) + " status=" + str(m.get(i,{}).get("status")) + "   (want True / loaded)") for i in ("elevenlabs","microsoft")]' \
	  || echo "  FAIL could not read the plugin list"
	@echo "== provider selected =="
	@-$(OC) capability tts status --gateway --json 2>/dev/null \
	  | python3 -c 'import json,sys; t=sys.stdin.read(); d=json.loads(t[t.index("{"):]); p=d.get("provider") or d.get("active") or d.get("activeProvider"); a=d.get("auto") or d.get("autoMode"); print("  provider=" + str(p) + " auto=" + str(a) + "   (want elevenlabs / inbound)"); (print("  raw: " + json.dumps(d)[:400]) if p is None else None)' \
	  || echo "  FAIL tts status unavailable - is the gateway up?"
	@echo "== config =="
	@-$(OC) config get messages.tts 2>/dev/null | grep -vE "^ Container" | sed 's/^/  /'
	@echo "== configured voice is usable =="
	@# Test the voice ID in the live config, not one typed in by hand.
	@-want=$$($(OC) config get messages.tts.providers.elevenlabs.speakerVoiceId 2>/dev/null | tr -d ' "\r'); \
	  $(OC) capability tts voices --provider elevenlabs --json 2>/dev/null \
	  | VOICE_WANT="$$want" python3 -c 'import json,os,sys; t=sys.stdin.read(); v=json.loads(t[t.index("["):]); m={x["id"]:x for x in v}; w=os.environ.get("VOICE_WANT","").strip(); print("  " + str(len(v)) + " voices in the catalogue"); print("  " + (w or "<none configured — run make voice-config VOICE_ID=...>") + ": " + (m[w]["name"] + "  [" + m[w]["category"] + "]" if w in m else "NOT usable — a Free account can only synthesise premade voices")) if w else print("  no speakerVoiceId in messages.tts — run make voice-config VOICE_ID=...")' \
	  || echo "  SKIP could not list voices"
	@echo "== talk block (what iOS Talk actually uses) =="
	@-tp=$$($(OC) config get talk.provider 2>/dev/null | tr -d ' "\r'); \
	  tv=$$($(OC) config get talk.providers.elevenlabs.voiceId 2>/dev/null | tr -d ' "\r'); \
	  mv=$$($(OC) config get messages.tts.providers.elevenlabs.speakerVoiceId 2>/dev/null | tr -d ' "\r'); \
	  if [ -z "$$tp" ]; then \
	    echo "  talk.provider unset — iOS Talk will use the DEVICE voice, not this gateway"; \
	  else \
	    echo "  talk.provider=$$tp   (want elevenlabs)"; \
	  fi; \
	  if [ "$$tv" = "$$mv" ]; then \
	    echo "  talk voiceId matches messages.tts ($$tv)"; \
	  else \
	    echo "  talk voiceId=$${tv:-<unset>} but messages.tts uses $$mv — the phone and Slack would not match"; \
	  fi
	@echo "== synthesis (spends ~16 characters) =="
	@if [ -n "$$($(COMPOSE) ps -q n3ppy 2>/dev/null)" ]; then \
	  $(COMPOSE) exec -T n3ppy sh -c 'node openclaw.mjs capability tts convert --gateway --text "testing one two" --output /tmp/verify-voice.mp3 >/tmp/verify-voice.log 2>&1; \
	    if [ -s /tmp/verify-voice.mp3 ]; then echo "  OK $$(wc -c < /tmp/verify-voice.mp3) bytes of audio  (want > 1000)"; \
	    else echo "  FAIL $$(tail -1 /tmp/verify-voice.log)"; fi; \
	    rm -f /tmp/verify-voice.mp3 /tmp/verify-voice.log'; \
	else \
	  echo "  gateway not running - start it with make up"; \
	fi
	@echo "== credits (needs user_read) =="
	@if [ -n "$$($(COMPOSE) ps -q n3ppy 2>/dev/null)" ]; then \
	  $(COMPOSE) exec -T n3ppy sh -c 'curl -s --max-time 15 -H "xi-api-key: $$ELEVENLABS_API_KEY" https://api.elevenlabs.io/v1/user/subscription \
	    | python3 -c "import json,sys; d=json.load(sys.stdin); print(\"  \" + str(d[\"character_count\"]) + \" / \" + str(d[\"character_limit\"]) + \" characters used this period\") if \"character_limit\" in d else print(\"  SKIP key has no user_read scope (expected on a TTS-only key) - check elevenlabs.io/app/usage\")"'; \
	else \
	  echo "  gateway not running - check elevenlabs.io/app/usage"; \
	fi

# When free credits run out, `voice-off` switches chat and Talk to keyless voices
# (Microsoft, device); `voice-on` switches back.
voice-off:
	$(OC) config set --batch-json '[{"path":"messages.tts.provider","value":"microsoft"},{"path":"talk.provider","value":"system"}]'
	@if [ -n "$$($(COMPOSE) ps -q n3ppy 2>/dev/null)" ]; then $(COMPOSE) restart n3ppy && sleep 15; fi
	@echo "voice-off: chat=microsoft, talk=system — keyless, spends no credits. Back with: make voice-on"

voice-on:
	$(OC) config set --batch-json '[{"path":"messages.tts.provider","value":"elevenlabs"},{"path":"talk.provider","value":"elevenlabs"}]'
	@if [ -n "$$($(COMPOSE) ps -q n3ppy 2>/dev/null)" ]; then $(COMPOSE) restart n3ppy && sleep 15; fi
	@echo "voice-on: chat and talk both back on elevenlabs."

# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------

up:
	$(COMPOSE) up -d

down:
	$(COMPOSE) down

restart:
	$(COMPOSE) restart

build:
	$(COMPOSE) build

# Block until every healthchecked container is healthy (up to 300 s; OpenSearch
# is the slow one). searxng and ollama-pull are not gated on.
wait:
	@echo "waiting for n3ppy + health + search-shim + opensearch + ollama + knowledge (up to 300s)..."
	@i=0; while [ $$i -lt 60 ]; do \
	  a=$$(docker inspect -f '{{.State.Health.Status}}' n3ppy 2>/dev/null); \
	  b=$$(docker inspect -f '{{.State.Health.Status}}' n3ppy-health 2>/dev/null); \
	  c=$$(docker inspect -f '{{.State.Health.Status}}' n3ppy-search-shim 2>/dev/null); \
	  d=$$(docker inspect -f '{{.State.Health.Status}}' n3ppy-opensearch 2>/dev/null); \
	  e=$$(docker inspect -f '{{.State.Health.Status}}' n3ppy-ollama 2>/dev/null); \
	  f=$$(docker inspect -f '{{.State.Health.Status}}' n3ppy-knowledge 2>/dev/null); \
	  if [ "$$a" = "healthy" ] && [ "$$b" = "healthy" ] && [ "$$c" = "healthy" ] \
	     && [ "$$d" = "healthy" ] && [ "$$e" = "healthy" ] && [ "$$f" = "healthy" ]; then \
	    echo "all healthy"; exit 0; fi; \
	  for s in "$$a" "$$b" "$$c" "$$d" "$$e" "$$f"; do \
	    if [ "$$s" = "unhealthy" ]; then \
	      echo "unhealthy (n3ppy=$$a health=$$b shim=$$c opensearch=$$d ollama=$$e knowledge=$$f) — check 'make logs'"; exit 1; fi; \
	  done; \
	  i=$$((i+1)); sleep 5; \
	done; echo "timed out (n3ppy=$$a health=$$b shim=$$c opensearch=$$d ollama=$$e knowledge=$$f) — check 'make logs'"; exit 1

logs:
	$(COMPOSE) logs -f n3ppy

stats:
	docker stats --no-stream n3ppy n3ppy-health n3ppy-search-shim n3ppy-searxng \
	  n3ppy-opensearch n3ppy-ollama n3ppy-knowledge

ps:
	$(COMPOSE) ps

# Container writes as 1000:1000; needed only when the host UID differs.
fix-perms:
	sudo chown -R 1000:1000 sandbox

# ---------------------------------------------------------------------------
# Server hygiene
# ---------------------------------------------------------------------------

# Nothing may listen on 0.0.0.0 (§9).
audit:
	@sudo ss -tlnp | grep -E '0\.0\.0\.0|\[::\]' \
	  && { echo "audit: FAIL — listeners above are world-facing"; exit 1; } \
	  || echo "audit: OK nothing on 0.0.0.0"
	@sudo ss -tlnp | grep -E '18789|18790' || echo "audit: WARN n3ppy ports not listening"

# Weekly disk reclaim. Prompts first; run while the stack is up to keep images.
prune:
	docker system prune -a

# Host headroom + nothing listening on 0.0.0.0 (server-side, Linux)
check:
	free -h
	df -h /
	sudo ss -tlnp
