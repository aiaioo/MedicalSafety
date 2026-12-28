#!/usr/bin/env bash
# Sets up, or updates, the AI workspace's runner on the droplet. Run there with sudo, from the app's directory:
#
#   sudo deploy/setup-ai.sh /home/<you>/.local/bin/claude
#
# The argument is the Claude Code program to copy (unmodified) for the runner; leave it out to keep the one it has.
# Then sign Claude in once, as the runner's user (it prints an address to open):
#
#   sudo -u case-ai env HOME=/var/lib/case-ai CLAUDE_CONFIG_DIR=/var/lib/case-ai/claude /opt/case-ai/claude auth login
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

id case-ai >/dev/null 2>&1 || useradd --system --home /var/lib/case-ai --shell /usr/sbin/nologin case-ai
install -d -m 755 /opt/case-ai
install -d -m 700 -o case-ai -g case-ai /var/lib/case-ai /var/lib/case-ai/claude /var/lib/case-ai/work
install -m 644 ai_runner/runner.py /opt/case-ai/runner.py
install -m 644 ai_sandbox/sandbox.py /opt/case-ai/sandbox.py
install -m 644 deploy/case-ai-sandbox.socket 'deploy/case-ai-sandbox@.service' /etc/systemd/system/
if [ -n "${1:-}" ]; then
  install -m 755 "$(readlink -f "$1")" /opt/case-ai/claude
fi
[ -x /opt/case-ai/claude ] || { echo "No /opt/case-ai/claude yet: give the program to copy as the argument." >&2; exit 1; }
install -m 644 deploy/case-ai-runner.service /etc/systemd/system/case-ai-runner.service
systemctl daemon-reload
systemctl enable --quiet case-ai-runner case-ai-sandbox.socket
systemctl restart case-ai-sandbox.socket
systemctl restart case-ai-runner
systemctl --no-pager --lines=0 status case-ai-runner
