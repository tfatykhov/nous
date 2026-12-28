# --- Dashboard build stage (Svelte v2) ---
FROM node:22-slim AS dashboard
WORKDIR /build
COPY dashboard-app/ ./dashboard-app/
RUN cd dashboard-app && npm ci && npm run build
# vite.config.ts outDir is ../static/dashboard-v2/dist => /build/static/dashboard-v2/dist

FROM python:3.12-slim

WORKDIR /app

# Install system tools, build deps, and agent runtime packages
RUN apt-get update && apt-get install -y --no-install-recommends \
    postgresql-client curl wget \
    git make jq tree ripgrep \
    sqlite3 \
    gcc python3-dev pkg-config libfreetype6-dev \
    pandoc \
    graphviz \
    nodejs npm \
    ffmpeg \
    tesseract-ocr \
    redis-tools \
    openssh-client \
    sudo \
    && rm -rf /var/lib/apt/lists/*

# Install GitHub CLI
RUN curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

# Create workspace directory
RUN mkdir -p /tmp/nous-workspace

# pyproject.toml alone first: the dependency layers below depend on it and nothing else, so a source change
# does not reinstall them. The package itself is installed after the source is copied (F5: non-editable install).
COPY pyproject.toml .

# Headless Chromium for Playwright (the agent's web research and web-app testing). The browser and its
# system libraries are baked into the image, so they survive a rebuild, and the directory is readable by
# every user, the job user included. This runs before the source is copied, so the layer is rebuilt only
# when pyproject.toml changes; the version comes from the agent extra's playwright pin, which also fixes
# the Chromium revision.
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
RUN pip install --no-cache-dir "$(python -c "import tomllib; print(next(d for d in tomllib.load(open('pyproject.toml', 'rb'))['project']['optional-dependencies']['agent'] if d.startswith('playwright')))")" \
    && python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* \
    && chmod -R a+rX /opt/ms-playwright

# Third-party dependencies, read from pyproject.toml alone: the core list plus the runtime, agent and rerank
# extras, the same set `pip install ".[runtime,agent,rerank]"` resolves. This layer (F042: [rerank] pulls
# sentence-transformers + torch, ~2GB) is rebuilt only when pyproject.toml changes. The rerank model itself
# (~90MB) is downloaded on first use into $HF_HOME and persisted via the huggingface_cache volume defined in
# docker-compose.yml.
RUN python -c "import tomllib; p = tomllib.load(open('pyproject.toml', 'rb'))['project']; print('\n'.join(p['dependencies'] + [d for e in ('runtime', 'agent', 'rerank') for d in p['optional-dependencies'][e]]))" \
      > /tmp/requirements.txt \
    && pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

COPY nous/ nous/
# The package itself; its dependencies are installed above.
RUN pip install --no-cache-dir --no-deps .

COPY sql/ sql/
# Owner download only. The API never imports or runs the PC helper.
COPY scripts/nous_chatgpt.py scripts/nous_chatgpt.py
# F110: the feature and reference docs, so the agent can read the docs of the code it runs (/app/docs).
COPY docs/features/ docs/features/
COPY docs/reference/ docs/reference/
COPY static/ static/
# Built Svelte dashboard (from the dashboard build stage above)
COPY --from=dashboard /build/static/dashboard-v2/dist ./static/dashboard-v2/dist

# Install Claude Code globally (npm), then create claude-runner user with access to it.
# runner.sh runs Claude Code as claude-runner to bypass root restriction on
# --dangerously-skip-permissions.
RUN npm install -g @anthropic-ai/claude-code

# Claude Code plugins, pre-installed into a read-only seed: a run registers the seed's marketplaces
# and loads its plugins with no download. Which ones a run loads is settings.json's enabledPlugins
# (in CLAUDE_CONFIG_DIR, on the workspace volume). Rebuilt each build, so plugins refresh per deploy.
ENV CLAUDE_CODE_PLUGIN_SEED_DIR=/opt/claude-plugins-seed
RUN export CLAUDE_CODE_PLUGIN_CACHE_DIR=/opt/claude-plugins-seed CLAUDE_CONFIG_DIR=/tmp/claude-seed-build \
    && claude plugin marketplace add anthropics/claude-plugins-official \
    && claude plugin marketplace add forrestchang/andrej-karpathy-skills \
    && claude plugin marketplace add tfatykhov/cognition-engines-marketplace \
    && for p in superpowers code-review feature-dev claude-md-management pr-review-toolkit \
         code-simplifier frontend-design; do \
         claude plugin install "$p@claude-plugins-official" || exit 1; \
       done \
    && claude plugin install andrej-karpathy-skills@karpathy-skills \
    && claude plugin install forge@cognition-engines \
    && rm -rf /tmp/claude-seed-build \
    && chmod -R a+rX /opt/claude-plugins-seed

# The workspace is shared by group: nous-shell has claude-runner's group as its first one, and a folder passes the
# group on to what is made in it. The ids are fixed because the files live on a volume.
# scripts/ops/share_workspace.sh gives a volume from before this the same rights.
RUN groupadd --gid 1000 claude-runner \
    && useradd --uid 1000 --gid claude-runner --create-home --shell /bin/bash claude-runner \
    && useradd --uid 1010 --gid claude-runner --create-home --shell /bin/bash nous-shell \
    && chmod 0700 /home/claude-runner /home/nous-shell \
    && for i in 0 1 2 3 4 5 6 7; do \
        useradd --uid "$((1020 + i))" --gid claude-runner --create-home --shell /usr/sbin/nologin "nous-key-$i" \
        && chmod 0700 "/home/nous-key-$i" || exit 1; \
    done \
    && chown root:claude-runner /tmp/nous-workspace \
    && chmod 3775 /tmp/nous-workspace \
    && install -d -m 0755 -o root -g root /tmp/nous-workspace/attachments /tmp/nous-workspace/goals \
        /tmp/nous-workspace/browser-task \
    && cd /tmp/nous-workspace \
    && install -d -m 2775 -o root -g claude-runner intentions dag-status skills plugins companion-assets heartbeat \
    && install -d -m 0700 -o root -g root .nous-undo .nous-reviews \
    && chmod -R a+rX "$(npm root -g)"

# The agent's commands run as nous-shell when NOUS_COMMAND_USER names it (nous/utils.py, command_start). It may start
# the job runner as claude-runner, with the environment of the command that starts it, as a start by root does. The
# two users are one level of trust, since both write the runner's folder: what separates is the line between them and
# the application's own user, which runs no file either of them can write.
RUN printf '%s\n' 'Defaults:nous-shell !env_reset' \
      'nous-shell ALL=(claude-runner) NOPASSWD: /tmp/nous-workspace/claude-jobs/runner.sh' \
      > /etc/sudoers.d/nous-shell \
    && chmod 0440 /etc/sudoers.d/nous-shell \
    && visudo -cq

# browser_task (F100) runs Chromium as nous-browser: a system user with no sudo, no login shell and no
# groups beyond its own, so a renderer exploit does not get root in the container that holds the
# database and API credentials. nous/browser/chromium-as-user.sh drops to it with setpriv; its home only
# holds Chromium's caches.
# iptables: the kernel egress rule that confines nous-browser to the local egress proxy
# (nous/browser/firewall.py; needs cap_add NET_ADMIN at run time).
RUN apt-get update && apt-get install -y --no-install-recommends iptables \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --create-home --home-dir /home/nous-browser --shell /usr/sbin/nologin nous-browser \
    && chmod 0755 /app/nous/browser/chromium-as-user.sh

# Docker copies the directory ownership into a fresh named volume. Only the API user writes here.
RUN install -d -m 0700 -o root -g root /var/lib/nous/chat-files /var/lib/nous/owner

HEALTHCHECK --interval=30s --timeout=10s \
  CMD curl -f http://localhost:8000/health || exit 1

EXPOSE 8000

# umask: what the application writes in the workspace can be edited by its group.
CMD ["sh", "-c", "umask 002 && exec python -m nous.main"]
