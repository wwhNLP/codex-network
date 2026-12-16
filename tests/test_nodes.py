"""离线验证多节点连通性测速、排序、控制器模式与显式代理列表模式。"""

from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse


PROJECT = Path(__file__).resolve().parents[1]

MOCK_CURL = r'''
import os
import sys

args = sys.argv[1:]
proxy = args[args.index("-x") + 1]
url = args[-1]

if "fast-all" in proxy:
    if "google.com" in url:
        print("204 0.120", end="")
    elif "openai.com" in url:
        print("401 0.180", end="")
    elif "anthropic.com" in url:
        print("405 0.150", end="")
    sys.exit(0)
elif "hk-google-only" in proxy:
    if "google.com" in url:
        print("204 0.050", end="")
    else:
        print("403 0.080", end="")
    sys.exit(0)
elif "slow-all" in proxy:
    if "google.com" in url:
        print("204 0.400", end="")
    elif "openai.com" in url:
        print("401 0.500", end="")
    elif "anthropic.com" in url:
        print("401 0.450", end="")
    sys.exit(0)
else:
    print("000 0.000", end="")
    sys.exit(7)
'''


class UnixHTTPServer(socketserver.ThreadingUnixStreamServer):
    allow_reuse_address = True


class MockControllerHandler(BaseHTTPRequestHandler):
    proxies_data = {}
    delay_map = {}
    required_secret = ""
    selected_calls = []

    def address_string(self):
        return "unix-client"

    def log_message(self, format, *args):
        return

    def _send_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check_auth(self):
        if self.required_secret:
            auth = self.headers.get("Authorization", "")
            if auth != f"Bearer {self.required_secret}":
                self._send_json(401, {"message": "Unauthorized"})
                return False
        return True

    def do_PUT(self):
        if not self._check_auth():
            return
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.startswith("/proxies/"):
            group_name = urllib.parse.unquote(parsed.path[len("/proxies/"):])
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            node_name = body.get("name", "")
            self.selected_calls.append((group_name, node_name))
            self.send_response(204)
            self.end_headers()
            return
        self._send_json(404, {"message": "Not Found"})

    def do_GET(self):
        if not self._check_auth():
            return

        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/version":
            self._send_json(200, {"meta": True, "version": "v1.19.test"})
            return
        if parsed.path == "/proxies":
            self._send_json(200, {"proxies": self.proxies_data})
            return
        if parsed.path.startswith("/proxies/") and parsed.path.endswith("/delay"):
            raw_name = parsed.path[len("/proxies/"):-len("/delay")]
            node_name = urllib.parse.unquote(raw_name)
            query = urllib.parse.parse_qs(parsed.query)
            url = query.get("url", [""])[0]
            key = (node_name, url)
            if key in self.delay_map and self.delay_map[key] is not None:
                self._send_json(200, {"delay": self.delay_map[key]})
            else:
                self._send_json(503, {"message": "An error occurred in the delay test"})
            return
        self._send_json(404, {"message": "Not Found"})


class NodesCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="codex-network-nodes-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        curl_mock = self.bin / "curl"
        curl_mock.write_text("#!" + sys.executable + "\n" + MOCK_CURL, encoding="utf-8")
        curl_mock.chmod(0o700)
        (self.bin / "bash").symlink_to("/bin/bash")
        self.env = os.environ.copy()
        self.env["PATH"] = str(self.bin) + os.pathsep + os.environ.get("PATH", "")
        self.env.pop("CODEX_NETWORK_CONTROLLER", None)
        self.env.pop("CODEX_NETWORK_CONTROLLER_SECRET", None)

    def run_nodes(self, *args, code=0, stdin_text=""):
        result = subprocess.run(
            ["/bin/bash", str(PROJECT / "codex-network"), "nodes", *args],
            cwd=self.root,
            env=self.env,
            input=stdin_text,
            text=True,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout, result.stderr

    def start_mock_controller(self, proxies, delay_map, secret=""):
        selected_calls = []

        class Handler(MockControllerHandler):
            pass

        Handler.proxies_data = proxies
        Handler.delay_map = delay_map
        Handler.required_secret = secret
        Handler.selected_calls = selected_calls
        # Unix socket 路径在 macOS 上有 104 字节上限，使用短路径。
        sock_dir = tempfile.TemporaryDirectory(prefix="cn-", dir="/tmp")
        self.addCleanup(sock_dir.cleanup)
        sock_path = os.path.join(sock_dir.name, "c.sock")
        server = UnixHTTPServer(sock_path, Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        self.last_selected_calls = selected_calls
        return sock_path

    def test_help(self):
        stdout, _ = self.run_nodes("--help")
        self.assertIn("Google", stdout)
        self.assertIn("--only-available", stdout)

    def test_explicit_nodes_sorting_and_json_output(self):
        nodes_file = self.root / "nodes.txt"
        nodes_file.write_text(
            "# 注释行\n"
            "香港-仅Google=http://hk-google-only.invalid:7897\n"
            "美国-慢速全通=http://slow-all.invalid:7897\n"
            "日本-快速全通=http://fast-all.invalid:7897\n"
            "不可用节点=http://dead.invalid:7897\n",
            encoding="utf-8",
        )
        stdout, _ = self.run_nodes("--nodes-file", str(nodes_file), "--json")
        data = json.loads(stdout)
        names = [row["name"] for row in data["nodes"]]
        self.assertEqual(names, ["日本-快速全通", "美国-慢速全通", "香港-仅Google", "不可用节点"])
        self.assertEqual(data["nodes"][0]["ok_count"], 3)
        self.assertEqual(data["nodes"][0]["avg_ms"], 150)
        self.assertEqual(data["nodes"][2]["ok_count"], 1)
        self.assertEqual(data["nodes"][3]["ok_count"], 0)
        self.assertEqual(data["summary"]["all_ok"], 2)

    def test_only_available_and_top_filters(self):
        stdout, _ = self.run_nodes(
            "--node", "jp=http://fast-all.invalid:7897",
            "--node", "us=http://slow-all.invalid:7897",
            "--node", "hk=http://hk-google-only.invalid:7897",
            "--only-available",
            "--top", "1",
            "--json",
        )
        data = json.loads(stdout)
        self.assertEqual([r["name"] for r in data["nodes"]], ["jp"])
        self.assertEqual(data["summary"]["tested"], 3)
        self.assertEqual(data["summary"]["shown"], 1)

    def test_single_target_selection(self):
        stdout, _ = self.run_nodes(
            "--node", "hk=http://hk-google-only.invalid:7897",
            "--node", "us=http://slow-all.invalid:7897",
            "-t", "google",
            "--json",
        )
        data = json.loads(stdout)
        # 仅测 Google 时，香港节点更快，应排第一
        self.assertEqual([r["name"] for r in data["nodes"]], ["hk", "us"])
        self.assertEqual(data["nodes"][0]["avg_ms"], 50)

    def test_all_nodes_unavailable_returns_exit_1(self):
        self.run_nodes("--node", "dead=http://dead.invalid:7897", code=1)

    def test_credential_redacted_when_unnamed_proxy(self):
        stdout, _ = self.run_nodes(
            "--node", "http://user:secretpass@fast-all.invalid:7897",
            "--dry-run",
        )
        self.assertNotIn("secretpass", stdout)
        self.assertIn("http://fast-all.invalid:7897", stdout)

    def test_controller_mode_group_secret_and_non_node_filtering(self):
        proxies = {
            "DIRECT": {"type": "Direct"},
            "REJECT": {"type": "Reject"},
            "PASS-RULE": {"type": "PassRule"},
            "Proxy": {"type": "Selector", "all": ["美国01", "新加坡01", "香港01", "DIRECT"]},
            "OtherGroup": {"type": "Selector", "all": ["欧洲01"]},
            "美国01": {"type": "Shadowsocks"},
            "新加坡01": {"type": "Vmess"},
            "香港01": {"type": "Shadowsocks"},
            "欧洲01": {"type": "Shadowsocks"},
        }
        delay_map = {
            ("美国01", "https://api.openai.com/v1/models"): 220,
            ("美国01", "https://api.anthropic.com/v1/messages"): 240,
            ("新加坡01", "https://api.openai.com/v1/models"): 110,
            ("新加坡01", "https://api.anthropic.com/v1/messages"): 130,
            ("香港01", "https://api.openai.com/v1/models"): None,
            ("香港01", "https://api.anthropic.com/v1/messages"): None,
        }
        endpoint = self.start_mock_controller(proxies, delay_map, secret="my-token")

        # 缺少 secret 应认证失败
        self.run_nodes("--controller", endpoint, code=1)

        # 带 secret + 指定 group + 只测 openai,claude
        stdout, _ = self.run_nodes(
            "--controller", endpoint,
            "--secret", "my-token",
            "--group", "Proxy",
            "-t", "openai,claude",
            "--json",
        )
        data = json.loads(stdout)
        names = [row["name"] for row in data["nodes"]]
        self.assertEqual(names, ["新加坡01", "美国01", "香港01"])
        self.assertNotIn("欧洲01", names)
        self.assertNotIn("PASS-RULE", names)
        self.assertEqual(data["nodes"][0]["avg_ms"], 120)

    def test_only_available_returns_exit_1_when_no_node_passes_all_targets(self):
        stdout, _ = self.run_nodes(
            "--node", "hk=http://hk-google-only.invalid:7897",
            "--only-available",
            "--json",
            code=1,
        )
        data = json.loads(stdout)
        self.assertEqual(data["nodes"], [])
        self.assertEqual(data["summary"]["all_ok"], 0)
        self.assertEqual(data["summary"]["any_ok"], 1)

    def test_invalid_arguments_return_exit_2(self):
        self.run_nodes("-t", "unknown", code=2)
        self.run_nodes("--timeout", "10", code=2)
        self.run_nodes("--concurrency", "0", code=2)
        self.run_nodes("--node", "ftp://example.invalid:21", code=2)
        self.run_nodes("--node", "http://example.invalid:99999", code=2)
        self.run_nodes("--node", "http://example.invalid:abc", code=2)
        self.run_nodes("--controller", "http://127.0.0.1:99999", code=2)
        self.run_nodes("--node", "a=http://fast-all.invalid:7897", "--controller", "http://127.0.0.1:9097", code=2)
        self.run_nodes("--google-url", "http://insecure.invalid", code=2)
        _, stderr = self.run_nodes("--node", "ftp://user:topsecret@example.invalid:21", code=2)
        self.assertNotIn("topsecret", stderr)

    def test_boolean_delay_from_controller_rejected(self):
        proxies = {"测试节点": {"type": "Shadowsocks"}}
        delay_map = {("测试节点", "https://www.google.com/generate_204"): True}
        endpoint = self.start_mock_controller(proxies, delay_map)
        stdout, _ = self.run_nodes("--controller", endpoint, "-t", "google", "--json", code=1)
        data = json.loads(stdout)
        self.assertEqual(data["nodes"][0]["ok_count"], 0)

    def test_positional_targets_and_auto_use_switch(self):
        proxies = {
            "GLOBAL": {"type": "Selector", "now": "DIRECT", "all": ["选择节点", "美国01", "日本01"]},
            "选择节点": {"type": "Selector", "now": "美国01", "all": ["美国01", "日本01"]},
            "美国01": {"type": "Shadowsocks"},
            "日本01": {"type": "Shadowsocks"},
        }
        delay_map = {
            ("美国01", "https://api.openai.com/v1/models"): 300,
            ("日本01", "https://api.openai.com/v1/models"): 110,
        }
        endpoint = self.start_mock_controller(proxies, delay_map)

        # dry-run + --use 不得发起切换
        self.run_nodes("openai", "--controller", endpoint, "--use", "--dry-run")
        self.assertEqual(self.last_selected_calls, [])

        # 位置参数 openai + --use 自动切换主 Selector 组到最快节点
        stdout, _ = self.run_nodes("openai", "--controller", endpoint, "--use")
        self.assertIn("★ 日本01", stdout)
        self.assertIn("已自动切换", stdout)
        self.assertEqual(self.last_selected_calls, [("选择节点", "日本01")])

    def test_interactive_rejects_auto_switch(self):
        _, stderr = self.run_nodes("-i", "--use", code=2)
        self.assertIn("--interactive", stderr)

    def test_pick_rejects_unreachable_node(self):
        proxies = {
            "选节点": {"type": "Selector", "now": "A", "all": ["A", "B"]},
            "A": {"type": "Shadowsocks"},
            "B": {"type": "Shadowsocks"},
        }
        endpoint = self.start_mock_controller(proxies, {("A", "https://api.openai.com/v1/models"): 100})
        self.run_nodes("openai", "--controller", endpoint, "--pick", stdin_text="²\n2\nq\n")
        self.assertEqual(self.last_selected_calls, [])

    def test_interactive_wizard_and_pick_switch(self):
        proxies = {
            "选择节点": {"type": "Selector", "now": "美国01", "all": ["美国01", "日本01"]},
            "美国01": {"type": "Shadowsocks"},
            "日本01": {"type": "Shadowsocks"},
        }
        delay_map = {
            ("美国01", "https://api.openai.com/v1/models"): 250,
            ("日本01", "https://api.openai.com/v1/models"): 120,
        }
        endpoint = self.start_mock_controller(proxies, delay_map)

        # -i: 选 2(仅 OpenAI) -> 回车(只看可用) -> 输入 1(切换第 1 名)
        stdout, _ = self.run_nodes("-i", "--controller", endpoint, stdin_text="2\n\n1\n")
        self.assertIn("已切换", stdout)
        self.assertEqual(self.last_selected_calls, [("选择节点", "日本01")])

        # --pick 输入 q 不切换
        self.last_selected_calls.clear()
        self.run_nodes("openai", "--controller", endpoint, "--pick", stdin_text="q\n")
        self.assertEqual(self.last_selected_calls, [])


if __name__ == "__main__":
    unittest.main()
