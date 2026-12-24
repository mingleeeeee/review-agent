# Image for the local runs (scripts/local-run.ps1). Each phase runs in its own container from this image
# with only the secrets it needs. The PR's own code never runs in it: its tests use python:3.12 (pr-tests.sh).
FROM node:20-bookworm-slim AS node

FROM python:3.12-slim-bookworm
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && apt-get update && apt-get install -y --no-install-recommends git ca-certificates curl gnupg \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update && apt-get install -y --no-install-recommends gh \
 && apt-get purge -y curl gnupg && apt-get autoremove -y && rm -rf /var/lib/apt/lists/* \
 && npm install -g @anthropic-ai/claude-code@2.1.335 \
 && git config --system safe.directory '*' \
 && git config --system user.name review-agent && git config --system user.email review-agent@users.noreply.github.com
ENV DISABLE_AUTOUPDATER=1 PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY agent/ agent/
COPY prompts/ prompts/
COPY config.json REVIEW_PLAYBOOK.md ./
# Mount points: state/ and reports/ (kept on the PC), work/ (this run), target/ (a Docker volume)
RUN mkdir -p state reports work target
ENTRYPOINT ["python", "-m", "agent.runner"]
