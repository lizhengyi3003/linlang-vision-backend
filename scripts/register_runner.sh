#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$HOME/.local/share/linlang-backend-runner"
test ! -f .runner
IFS= read -r ACTIONS_RUNNER_INPUT_TOKEN
ACTIONS_RUNNER_INPUT_TOKEN=${ACTIONS_RUNNER_INPUT_TOKEN%$'\r'}
export ACTIONS_RUNNER_INPUT_TOKEN
./config.sh --unattended --url https://github.com/lizhengyi3003/linlang-vision-backend \
  --name class-home-linlang-backend --labels class-home --work _work
unset ACTIONS_RUNNER_INPUT_TOKEN
chmod 600 .runner .credentials
test ! -f .credentials_rsaparams || chmod 600 .credentials_rsaparams
mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/linlang-github-runner.service" <<'UNIT'
[Unit]
Description=Linlang backend repository GitHub Actions runner
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=%h/.local/share/linlang-backend-runner
ExecStart=%h/.local/share/linlang-backend-runner/run.sh
Restart=on-failure
RestartSec=10
UMask=0077

[Install]
WantedBy=default.target
UNIT
systemctl --user daemon-reload
systemctl --user enable --now linlang-github-runner.service
systemctl --user is-active linlang-github-runner.service
