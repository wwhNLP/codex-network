# codex-network

在 Mac 上管理远程 Codex 的 SSH 代理隧道，或单独测试本机代理节点。

```bash
git clone https://github.com/wwhNLP/codex-network.git
cd codex-network
./codex-network
```

已下载项目？在项目目录运行 **`./codex-network`**，按编号选择即可。

- **测节点**　选 `1`，按提示选择服务。需要 Python 3 和已运行的 Clash Verge 或 Mihomo。测速后输入 `q` 保持当前节点，回车会切换到第 1 名。
- **连服务器**　选 `2`，填写配置名和 SSH 别名。端口可按回车使用默认值。输入 `y` 启动隧道并设置登录自启，然后按提示配置 VS Code。
- **管理已有连接**　直接选服务器编号，按提示诊断、启动、修复或停止。每次只操作选中的服务器。

## 直接运行命令

运行 `./codex-network help` 查看命令。输入或输出重定向时，无参数运行也会显示帮助。

| 我想做什么 | 从这里开始 |
| --- | --- |
| 第一次连接远程服务器 | [配置 SSH、隧道和 VS Code](docs/remote.md) |
| 排查已有连接 | `./codex-network list` 查看配置名，再运行 `./codex-network doctor dev` |
| 查看修复计划 | `./codex-network repair dev --dry-run` |
| 测试到 OpenAI 的连通性 | `./codex-network nodes openai` |
| 测速后手动选节点 | `./codex-network nodes -i`，详见[节点测速与切换](docs/nodes.md) |

## 远程 Codex 联网

`dev` 是本地配置名，`remote-dev` 是 SSH 别名。首次使用前，启动本机 HTTP 代理，手动执行 `ssh remote-dev` 确认指纹和密钥认证，再返回 Mac 终端。

```bash
./codex-network init dev --host remote-dev
./codex-network start dev
```

默认本机代理端口为 `7897`。在 VS Code 的远端设置中合并 `"http.proxy": "http://127.0.0.1:17897"`，重新加载窗口后运行 `./codex-network doctor dev`。

### 隧道命令

| 命令 | 用途 |
| --- | --- |
| `./codex-network init [profile] [选项]` | 创建本地配置，默认名称 `default`；不连接 SSH，也不启动服务 |
| `./codex-network start [profile\|all]` | 创建并加载本用户 launchd 隧道任务，登录后自动启动、断线自动重连 |
| `./codex-network doctor [profile\|all]` | 只读诊断，不修改配置或重启服务 |
| `./codex-network repair [profile\|all]` | 重启受管理的隧道，再诊断验证 |
| `./codex-network stop [profile\|all]` | 停止隧道并禁用其自动启动，保留本地配置 |
| `./codex-network list` | 显示已有配置 |
| `./codex-network help` | 查看参数说明 |

`start`、`doctor`、`repair`、`stop` 默认处理 `all`。修改服务前可用 `--dry-run` 查看计划，例如 `./codex-network repair work --dry-run`。`init` 支持 `--host`、`--local-port`、`--remote-port`；非交互运行时必须提供 `--host`。

[多服务器配置](docs/remote.md#配置与多服务器) · [诊断与常见问题](docs/remote.md#诊断与常见问题) · [停止与卸载](docs/remote.md#停止与卸载)

## 本机代理节点

无需配置 SSH 隧道。运行 `./codex-network nodes` 测试 Google、OpenAI 和 Claude，默认只测速。`--use` 会自动切换节点。更多选项见[节点测速与切换](docs/nodes.md)。

## 开发验证

在项目目录运行语法检查和回归测试；测试需要本机 Python 3，不增加工具本身的运行依赖：

```bash
for script in codex-network lib/*.sh; do
  bash -n "$script" || exit 1
done
python3 -m unittest discover -s tests -v
```

CI 配置在 macOS 和 Linux 上执行自动检查；真实 macOS launchd、SSH 服务和代理链路仍需要在自己的环境中验证。

采用 [MIT License](LICENSE)。
