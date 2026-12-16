# codex-network

让 Linux 服务器上的 Codex 通过 Mac 的 HTTP 代理联网。也可以单独测试代理节点到 Google、OpenAI 和 Claude 的连通性。

## 快速开始

在 Mac 终端运行以下命令，按菜单编号操作。

```bash
git clone https://github.com/wwhNLP/codex-network.git
cd codex-network
./codex-network
```

- **1 · 测试节点**　需要 Python 3 和运行中的 Clash Verge 或 Mihomo。测速后输入 `q` 保持当前节点，直接回车会切换到第 1 名。
- **2 · 添加服务器**　先启动本机代理，确认能用 SSH 密钥登录服务器。按提示填写配置，输入 `y` 启动隧道并开启登录自启，再按提示设置 VS Code 远端代理。
- **已有服务器**　选择服务器编号，诊断网络或管理该服务器的隧道。

只想测速、不切换节点？运行 `./codex-network nodes`。查看全部命令请运行 `./codex-network help`。

[远程连接与排障](docs/remote.md) · [节点测速与切换](docs/nodes.md) · [MIT 许可证](LICENSE)
