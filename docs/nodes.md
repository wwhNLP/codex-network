# 多节点连通性测速（Google / OpenAI / Claude）

[返回命令首页](../README.md)

`nodes` 命令使用本机 Python 3 标准库，测试独立代理时还需要 curl，支持一键并发测试不同代理节点到 Google、OpenAI、Claude 的连通性，自动标记当前正在使用的节点（`★`），并按「可用目标数优先、平均延迟升序」给出推荐节点。

默认自动发现本机 Clash Verge / Mihomo 代理客户端，无需任何配置即可运行：

```bash
# 一键测速（Google + OpenAI + Claude），带实时进度条并推荐最快节点
./codex-network nodes

# 交互向导：零参数门槛，选服务 → 测速 → 输入序号直接切换节点
./codex-network nodes -i

# 快捷指定目标（无需记 -t 参数）
./codex-network nodes openai
./codex-network nodes openai claude

# 测速后按序号切换，或直接自动切换至第 1 名可用节点
./codex-network nodes --pick
./codex-network nodes --use

# 按地区关键词筛选、只看全通节点，或展示全部节点
./codex-network nodes --filter "美国|日本|新加坡" --only-available
./codex-network nodes --all

# 测试独立代理列表（支持 http/https/socks5/socks5h）或输出 JSON
./codex-network nodes --node "us=http://127.0.0.1:7897" --node "jp=socks5h://127.0.0.1:1080"
./codex-network nodes --nodes-file nodes.txt --json

# 仅查看将要测试的节点与目标，不发起网络探测或切换
./codex-network nodes --dry-run
```

默认探测地址与判定规则：
- `google`：`https://www.google.com/generate_204`（预期 HTTP `200/204`）
- `openai`：`https://api.openai.com/v1/models`（预期 HTTP `200/401`，过滤地区 403 拦截）
- `claude`：`https://api.anthropic.com/v1/messages`（预期 HTTP `200/400/401/405`，过滤地区 403 拦截）

默认只测速。`--pick` 和 `-i` 支持手动选择节点，`--use` 会自动切换到排名第一的可用节点。高级参数可通过 `./codex-network nodes --help` 查看。
