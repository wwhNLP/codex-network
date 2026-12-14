#!/usr/bin/env bash
# 并发测试多个代理节点到 Google、OpenAI、Claude 的连通性并排序。
set -u
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=common.sh
source "$SCRIPT_DIR/common.sh"

require_commands python3 || exit 2
exec python3 "$SCRIPT_DIR/nodes.py" "$@"
