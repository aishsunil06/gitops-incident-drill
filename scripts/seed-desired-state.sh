#!/usr/bin/env bash
# Push the chart in this repository into the cluster's git server, which is
# what Argo CD reconciles against. Run once after bootstrap.
#
#   ./scripts/seed-desired-state.sh <node-ip> [git-node-port]
set -euo pipefail

NODE_IP="${1:?usage: seed-desired-state.sh <node-ip> [git-node-port]}"
GIT_PORT="${2:-30418}"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

cp -r "$REPO_ROOT/charts" "$WORK/"
cd "$WORK"
git init -q -b main
git config user.name "Aishwarya Sunil"
git config user.email "aishsunil06@gmail.com"
git add -A
git commit -qm "Desired state: checkout-api v1, no faults"
git remote add origin "git://${NODE_IP}:${GIT_PORT}/drill.git"

# Force, because seeding is explicitly a reset of desired state: a previous
# drill leaves revert commits behind and the next run should not inherit them.
git push -q --force origin main

echo "seeded git://${NODE_IP}:${GIT_PORT}/drill.git at $(git rev-parse --short HEAD)"
echo "ask the controller to look now:"
echo "  kubectl -n argocd annotate app checkout argocd.argoproj.io/refresh=hard --overwrite"
