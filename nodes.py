#!/usr/bin/env python3
"""测试多个代理节点到 Google、OpenAI、Claude 的连通性并按可用性排序。"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import unicodedata
import urllib.parse

DEFAULT_TARGETS = {
    "google": {
        "label": "Google",
        "url": "https://www.google.com/generate_204",
        "expected": (200, 204),
    },
    "openai": {
        "label": "OpenAI",
        "url": "https://api.openai.com/v1/models",
        "expected": (200, 401),
    },
    "claude": {
        "label": "Claude",
        "url": "https://api.anthropic.com/v1/messages",
        "expected": (200, 400, 401, 405),
    },
}

TARGET_ORDER = ("google", "openai", "claude")

NON_NODE_TYPES = frozenset({
    "Selector",
    "URLTest",
    "Fallback",
    "LoadBalance",
    "Relay",
    "Direct",
    "Reject",
    "RejectDrop",
    "Pass",
    "PassRule",
    "Compatible",
})

ALLOWED_PROXY_SCHEMES = frozenset({"http", "https", "socks5", "socks5h"})
HTTPS_URL_RE = re.compile(r"^https://[^/\s@]+(?:/\S*)?$")


class NodesError(Exception):
    """带有 CLI 退出码的受控异常。"""

    def __init__(self, message, exit_code=1):
        super().__init__(message)
        self.exit_code = exit_code


class UnixHTTPConnection(http.client.HTTPConnection):
    """通过 Unix domain socket 访问 Clash/Mihomo 控制器 API。"""

    def __init__(self, socket_path, timeout=5.0):
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self.socket_path)
        except OSError:
            sock.close()
            raise
        self.sock = sock


class ControllerClient:
    """Clash / Mihomo REST 控制器客户端（支持 Unix socket 和 HTTP）。"""

    def __init__(self, endpoint, secret="", timeout=5.0):
        self.endpoint = endpoint
        self.display_endpoint = endpoint
        self.secret = secret
        self.timeout = timeout
        if endpoint.startswith("unix://"):
            self.kind = "unix"
            self.socket_path = endpoint[len("unix://"):]
            self.host = "localhost"
            self.port = 80
            self.use_https = False
            self.base_path = ""
        elif endpoint.startswith("http://") or endpoint.startswith("https://"):
            parsed = urllib.parse.urlparse(endpoint)
            try:
                parsed_port = parsed.port
            except ValueError as exc:
                raise NodesError(f"无效的控制器端口：{redact_proxy_url(endpoint)}", exit_code=2) from exc
            if not parsed.hostname:
                raise NodesError(f"无效的控制器地址：{redact_proxy_url(endpoint)}", exit_code=2)
            if parsed_port is not None and not (1 <= parsed_port <= 65535):
                raise NodesError(f"无效的控制器端口：{redact_proxy_url(endpoint)}", exit_code=2)
            self.kind = "http"
            self.socket_path = ""
            self.host = parsed.hostname
            self.use_https = parsed.scheme == "https"
            self.port = parsed_port or (443 if self.use_https else 80)
            self.base_path = parsed.path.rstrip("/")
            self.display_endpoint = redact_proxy_url(endpoint)
        else:
            self.kind = "unix"
            self.socket_path = endpoint
            self.host = "localhost"
            self.port = 80
            self.use_https = False
            self.base_path = ""

    def _open(self, timeout=None):
        req_timeout = self.timeout if timeout is None else timeout
        if self.kind == "unix":
            return UnixHTTPConnection(self.socket_path, timeout=req_timeout)
        if self.use_https:
            return http.client.HTTPSConnection(self.host, self.port, timeout=req_timeout)
        return http.client.HTTPConnection(self.host, self.port, timeout=req_timeout)

    def get_json(self, path, timeout=None):
        headers = {"Accept": "application/json"}
        if self.secret:
            headers["Authorization"] = f"Bearer {self.secret}"
        conn = self._open(timeout=timeout)
        try:
            conn.request("GET", self.base_path + path, headers=headers)
            resp = conn.getresponse()
            body = resp.read()
            status = resp.status
        finally:
            conn.close()
        try:
            payload = json.loads(body.decode("utf-8", "replace")) if body else {}
        except json.JSONDecodeError:
            payload = {}
        return status, payload

    def check_version(self):
        try:
            status, payload = self.get_json("/version", timeout=2.0)
        except (OSError, http.client.HTTPException):
            return False
        return status == 200 and isinstance(payload, dict) and "version" in payload

    def list_proxies(self):
        try:
            status, payload = self.get_json("/proxies", timeout=5.0)
        except (OSError, http.client.HTTPException) as exc:
            raise NodesError(f"无法连接控制器 {self.display_endpoint}：{exc}", exit_code=1) from exc
        if status == 401:
            raise NodesError("控制器认证失败，请使用 --secret 或 CODEX_NETWORK_CONTROLLER_SECRET 提供密钥。", exit_code=1)
        if status != 200 or not isinstance(payload, dict) or "proxies" not in payload:
            raise NodesError(f"无法从控制器读取代理列表（HTTP {status}）。", exit_code=1)
        return payload["proxies"]

    def probe_delay(self, node_name, url, timeout_ms, expected_codes):
        expected_str = "/".join(str(code) for code in expected_codes)
        query = urllib.parse.urlencode({
            "url": url,
            "timeout": timeout_ms,
            "expected": expected_str,
        })
        path = f"/proxies/{urllib.parse.quote(node_name, safe='')}/delay?{query}"
        req_timeout = max(timeout_ms / 1000.0 + 3.0, 5.0)
        try:
            status, payload = self.get_json(path, timeout=req_timeout)
        except (OSError, http.client.HTTPException) as exc:
            return {"ok": False, "delay_ms": None, "error": str(exc)}
        raw_delay = payload.get("delay") if isinstance(payload, dict) else None
        if status == 200 and not isinstance(raw_delay, bool) and isinstance(raw_delay, (int, float)):
            delay = int(round(raw_delay))
            if delay > 0:
                return {"ok": True, "delay_ms": delay, "error": ""}
        message = payload.get("message", f"HTTP {status}") if isinstance(payload, dict) else f"HTTP {status}"
        return {"ok": False, "delay_ms": None, "error": str(message)}


def candidate_controllers():
    """按优先级生成自动探测的控制器候选列表。"""
    candidates = []
    env_endpoint = os.environ.get("CODEX_NETWORK_CONTROLLER", "").strip()
    if env_endpoint:
        candidates.append(env_endpoint)
    tmpdir = os.environ.get("TMPDIR", "").strip()
    socket_candidates = []
    if tmpdir:
        socket_candidates.append(os.path.join(tmpdir, "verge-mihomo.sock"))
    socket_candidates.extend([
        "/tmp/verge/verge-mihomo.sock",
        "/tmp/clash-verge-rev.sock",
    ])
    for path in socket_candidates:
        if os.path.exists(path) and path not in candidates:
            candidates.append(path)
    for url in ("http://127.0.0.1:9097", "http://127.0.0.1:9090"):
        if url not in candidates:
            candidates.append(url)
    return candidates


def discover_controller(explicit_endpoint="", secret=""):
    """发现可用的 Clash/Mihomo 控制器。"""
    if explicit_endpoint:
        client = ControllerClient(explicit_endpoint, secret=secret)
        return client

    for endpoint in candidate_controllers():
        try:
            client = ControllerClient(endpoint, secret=secret, timeout=2.0)
            if client.check_version():
                return client
        except (OSError, NodesError):
            continue
    raise NodesError(
        "未自动发现可用的 Clash/Mihomo 控制器。\n"
        "请启动代理客户端，或使用 --controller <unix_sock|http://host:port> 指定控制器，"
        "也可使用 --nodes-file / --node 测试独立代理地址。",
        exit_code=1,
    )


def extract_controller_nodes(proxies, group_name=""):
    """从 /proxies 响应中提取实际代理节点列表。"""
    if group_name:
        if group_name not in proxies:
            raise NodesError(f"找不到代理组：{group_name}", exit_code=2)
        visited = set()
        result = []

        def collect(name):
            if name in visited:
                return
            visited.add(name)
            info = proxies.get(name)
            if not isinstance(info, dict):
                return
            node_type = info.get("type", "")
            if node_type in NON_NODE_TYPES:
                for child in info.get("all") or []:
                    collect(child)
            else:
                result.append({"name": name, "type": node_type or "Proxy"})

        collect(group_name)
        return result

    nodes = []
    for name, info in proxies.items():
        if not isinstance(info, dict):
            continue
        node_type = info.get("type", "")
        if node_type in NON_NODE_TYPES:
            continue
        nodes.append({"name": name, "type": node_type or "Proxy"})
    return nodes


def redact_proxy_url(proxy_url):
    """隐藏代理地址中的凭据信息，避免泄露到终端或 JSON 输出。"""
    parsed = urllib.parse.urlparse(proxy_url)
    if "@" not in parsed.netloc:
        return proxy_url
    host_part = parsed.netloc.rsplit("@", 1)[1]
    return urllib.parse.urlunparse((parsed.scheme, host_part, parsed.path, "", "", ""))


def parse_proxy_spec(spec, source_desc):
    """解析 '名称=代理URL' 或 '代理URL' 节点定义。"""
    raw = spec.strip()
    if not raw:
        raise NodesError(f"{source_desc}：节点定义不能为空。", exit_code=2)
    if "=" in raw and "://" in raw:
        eq_idx = raw.index("=")
        scheme_idx = raw.index("://")
        if eq_idx < scheme_idx:
            name = raw[:eq_idx].strip()
            proxy_url = raw[eq_idx + 1:].strip()
        else:
            name = ""
            proxy_url = raw
    else:
        name = ""
        proxy_url = raw

    safe_url = redact_proxy_url(proxy_url)
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in proxy_url):
        raise NodesError(f"{source_desc}：代理地址不能包含空白或控制字符：{safe_url}", exit_code=2)
    parsed = urllib.parse.urlparse(proxy_url)
    try:
        parsed_port = parsed.port
    except ValueError as exc:
        raise NodesError(f"{source_desc}：代理端口无效：{safe_url}", exit_code=2) from exc
    if parsed.scheme.lower() not in ALLOWED_PROXY_SCHEMES or not parsed.hostname:
        raise NodesError(
            f"{source_desc}：代理地址必须使用 http/https/socks5/socks5h 且包含主机名：{safe_url}",
            exit_code=2,
        )
    if parsed_port is not None and not (1 <= parsed_port <= 65535):
        raise NodesError(f"{source_desc}：代理端口无效：{safe_url}", exit_code=2)

    node_name = name or safe_url
    return {
        "name": node_name,
        "type": parsed.scheme.upper(),
        "proxy_url": proxy_url,
        "display_url": safe_url,
    }


def load_explicit_nodes(nodes_file="", inline_nodes=None):
    """从文件或命令行参数加载显式代理节点。"""
    nodes = []
    if nodes_file:
        path = Path(nodes_file)
        if not path.is_file():
            raise NodesError(f"找不到节点文件：{nodes_file}", exit_code=2)
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise NodesError(f"无法读取节点文件 {nodes_file}：{exc}", exit_code=2) from exc
        for line_no, raw_line in enumerate(lines, start=1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            nodes.append(parse_proxy_spec(line, f"{nodes_file}:{line_no}"))
    for idx, spec in enumerate(inline_nodes or [], start=1):
        nodes.append(parse_proxy_spec(spec, f"--node #{idx}"))
    return nodes


def probe_via_curl(proxy_url, url, timeout_ms, expected_codes):
    """通过 curl 使用指定代理探测目标地址。"""
    timeout_sec = f"{max(timeout_ms / 1000.0, 0.5):.3f}"
    cmd = [
        "curl",
        "-q",
        "--noproxy",
        "",
        "-x",
        proxy_url,
        "-o",
        os.devnull,
        "-sS",
        "-w",
        "%{http_code} %{time_total}",
        "--connect-timeout",
        timeout_sec,
        "--max-time",
        timeout_sec,
        url,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=max(timeout_ms / 1000.0 + 3.0, 5.0),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "delay_ms": None, "http_code": 0, "error": "timeout"}
    except OSError as exc:
        return {"ok": False, "delay_ms": None, "http_code": 0, "error": str(exc)}

    parts = proc.stdout.strip().split()
    http_code = int(parts[0]) if parts and parts[0].isdigit() else 0
    try:
        delay_ms = int(round(float(parts[1]) * 1000)) if len(parts) >= 2 else None
    except ValueError:
        delay_ms = None

    if proc.returncode == 0 and http_code in expected_codes:
        return {"ok": True, "delay_ms": delay_ms if delay_ms is not None else 0, "http_code": http_code, "error": ""}
    err = f"HTTP {http_code}" if http_code else (proc.stderr.strip() or f"curl exit {proc.returncode}")
    return {"ok": False, "delay_ms": None, "http_code": http_code, "error": err}


def parse_targets(target_args, url_overrides):
    """解析并校验要测试的目标服务列表。"""
    selected = []
    raw_items = target_args or ["all"]
    for item in raw_items:
        for token in item.split(","):
            key = token.strip().lower()
            if not key:
                continue
            if key == "all":
                for name in TARGET_ORDER:
                    if name not in selected:
                        selected.append(name)
            elif key in DEFAULT_TARGETS:
                if key not in selected:
                    selected.append(key)
            else:
                raise NodesError(
                    f"未知目标：{token}；可选值为 google、openai、claude 或 all。",
                    exit_code=2,
                )
    if not selected:
        raise NodesError("至少需要指定一个测试目标（google、openai、claude 或 all）。", exit_code=2)

    targets = []
    for key in selected:
        spec = dict(DEFAULT_TARGETS[key])
        override = url_overrides.get(key)
        if override:
            if not HTTPS_URL_RE.match(override):
                raise NodesError(f"--{key}-url 必须是无凭据、无空白的 HTTPS 地址。", exit_code=2)
            spec["url"] = override
        spec["key"] = key
        targets.append(spec)
    return targets


def filter_nodes(nodes, include_pattern="", exclude_pattern=""):
    """按正则表达式筛选节点。"""
    result = list(nodes)
    if include_pattern:
        try:
            inc_re = re.compile(include_pattern, re.IGNORECASE)
        except re.error as exc:
            raise NodesError(f"无效的 --filter 正则：{exc}", exit_code=2) from exc
        result = [node for node in result if inc_re.search(node["name"])]
    if exclude_pattern:
        try:
            exc_re = re.compile(exclude_pattern, re.IGNORECASE)
        except re.error as exc:
            raise NodesError(f"无效的 --exclude 正则：{exc}", exit_code=2) from exc
        result = [node for node in result if not exc_re.search(node["name"])]
    return result


def probe_single_target(node, target, mode, controller, timeout_ms):
    """测试单个节点到单个目标服务的连通性。"""
    if mode == "controller":
        return controller.probe_delay(
            node["name"],
            target["url"],
            timeout_ms,
            target["expected"],
        )
    return probe_via_curl(
        node["proxy_url"],
        target["url"],
        timeout_ms,
        target["expected"],
    )


def summarize_node(node, targets, results):
    """汇总单个节点在所有目标上的探测结果。"""
    ok_delays = [
        results[t["key"]]["delay_ms"]
        for t in targets
        if results[t["key"]]["ok"] and results[t["key"]]["delay_ms"] is not None
    ]
    ok_count = sum(1 for item in results.values() if item["ok"])
    avg_ms = int(round(sum(ok_delays) / len(ok_delays))) if ok_delays else None
    return {
        "name": node["name"],
        "type": node["type"],
        "ok_count": ok_count,
        "total_targets": len(targets),
        "all_ok": ok_count == len(targets),
        "avg_ms": avg_ms,
        "results": results,
    }


def sort_results(rows):
    """按可用目标数降序、平均延迟升序、节点名升序排列。"""
    return sorted(
        rows,
        key=lambda row: (
            -row["ok_count"],
            row["avg_ms"] if row["avg_ms"] is not None else float("inf"),
            row["name"],
        ),
    )


def display_width(text):
    """估算终端等宽字符宽度，兼容中文与常见符号。"""
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        if unicodedata.east_asian_width(ch) in ("W", "F"):
            width += 2
        else:
            width += 1
    return width


def pad_right(text, target_width):
    diff = target_width - display_width(text)
    return text + (" " * max(diff, 0))


def pad_left(text, target_width):
    diff = target_width - display_width(text)
    return (" " * max(diff, 0)) + text


def truncate_display(text, max_width):
    if display_width(text) <= max_width:
        return text
    out = []
    cur = 0
    for ch in text:
        w = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
        if cur + w + 1 > max_width:
            break
        out.append(ch)
        cur += w
    return "".join(out) + "…"


def format_table(rows, targets, source_label, summary):
    """渲染终端表格输出。"""
    lines = [
        f"节点来源：{source_label}",
        "测试目标：" + "，".join(f"{t['label']} ({t['url']})" for t in targets),
        "",
    ]
    if not rows:
        lines.append("没有符合条件的节点。")
        return "\n".join(lines)

    name_col_width = min(max([display_width("节点")] + [display_width(r["name"]) for r in rows]), 34)
    header = [
        pad_left("排名", 4),
        pad_right("节点", name_col_width),
        pad_left("可用", 5),
        pad_left("均延迟", 8),
    ]
    for t in targets:
        header.append(pad_left(t["label"], 10))
    header_line = "  ".join(header)
    lines.append(header_line)
    lines.append("-" * display_width(header_line))

    for idx, row in enumerate(rows, start=1):
        avail = f"{row['ok_count']}/{row['total_targets']}"
        avg_str = f"{row['avg_ms']}ms" if row["avg_ms"] is not None else "-"
        cols = [
            pad_left(str(idx), 4),
            pad_right(truncate_display(row["name"], name_col_width), name_col_width),
            pad_left(avail, 5),
            pad_left(avg_str, 8),
        ]
        for t in targets:
            res = row["results"][t["key"]]
            cell = f"{res['delay_ms']}ms" if res["ok"] else "不可用"
            cols.append(pad_left(cell, 10))
        lines.append("  ".join(cols))

    lines.append("")
    lines.append(
        f"统计：共测试 {summary['tested']} 个节点，展示 {summary['shown']} 个；"
        f"全部目标可用 {summary['all_ok']} 个，至少一个目标可用 {summary['any_ok']} 个。"
    )
    return "\n".join(lines)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="./codex-network nodes",
        description="并发测试多个代理节点到 Google、OpenAI、Claude 的连通性，并按可用性和延迟排序。",
    )
    parser.add_argument(
        "-t",
        "--target",
        action="append",
        help="测试目标：google、openai、claude、all，可逗号分隔或重复指定（默认：all）",
    )
    parser.add_argument(
        "--controller",
        default="",
        help="Clash/Mihomo 控制器地址（Unix socket 路径或 http://host:port；默认自动发现）",
    )
    parser.add_argument(
        "--secret",
        default=os.environ.get("CODEX_NETWORK_CONTROLLER_SECRET", ""),
        help="Clash/Mihomo 控制器密钥（也可通过 CODEX_NETWORK_CONTROLLER_SECRET 设置）",
    )
    parser.add_argument(
        "--group",
        default="",
        help="仅测试指定 Clash/Mihomo 代理组内的节点",
    )
    parser.add_argument(
        "--nodes-file",
        default="",
        help="独立代理节点列表文件（每行 '名称=http://host:port' 或 'http://host:port'）",
    )
    parser.add_argument(
        "--node",
        action="append",
        default=[],
        help="直接指定独立代理节点（'名称=http://host:port' 或 'http://host:port'，可重复）",
    )
    parser.add_argument(
        "--filter",
        default="",
        help="只测试名称匹配该正则的节点（不区分大小写）",
    )
    parser.add_argument(
        "--exclude",
        default="",
        help="排除名称匹配该正则的节点（不区分大小写）",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=5000,
        help="单次探测超时时间（毫秒，范围 500–60000，默认 5000）",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=16,
        help="并发探测线程数（范围 1–64，默认 16）",
    )
    parser.add_argument(
        "--only-available",
        action="store_true",
        help="只显示全部目标均可用的节点",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=0,
        help="只显示排序后的前 N 个节点",
    )
    parser.add_argument(
        "--google-url",
        default="",
        help="覆盖 Google 探测地址（需为 HTTPS URL）",
    )
    parser.add_argument(
        "--openai-url",
        default="",
        help="覆盖 OpenAI 探测地址（需为 HTTPS URL）",
    )
    parser.add_argument(
        "--claude-url",
        default="",
        help="覆盖 Claude 探测地址（需为 HTTPS URL）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="以 JSON 格式输出结果",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只列出将要测试的节点和目标，不发起实际网络探测",
    )
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)

    if not (500 <= args.timeout <= 60000):
        raise NodesError("--timeout 必须在 500 到 60000 毫秒之间。", exit_code=2)
    if not (1 <= args.concurrency <= 64):
        raise NodesError("--concurrency 必须在 1 到 64 之间。", exit_code=2)
    if args.top < 0:
        raise NodesError("--top 不能为负数。", exit_code=2)

    targets = parse_targets(
        args.target,
        {
            "google": args.google_url,
            "openai": args.openai_url,
            "claude": args.claude_url,
        },
    )

    use_explicit = bool(args.nodes_file or args.node)
    if use_explicit and (args.controller or args.group):
        raise NodesError("--nodes-file/--node 不能与 --controller/--group 同时使用。", exit_code=2)

    controller = None
    if use_explicit:
        mode = "proxy"
        if not args.dry_run and shutil.which("curl") is None:
            raise NodesError("缺少命令：curl", exit_code=2)
        nodes = load_explicit_nodes(args.nodes_file, args.node)
        source_label = f"显式代理列表（{len(nodes)} 个）"
    else:
        mode = "controller"
        controller = discover_controller(args.controller, secret=args.secret)
        proxies = controller.list_proxies()
        nodes = extract_controller_nodes(proxies, group_name=args.group)
        source_label = f"Clash/Mihomo ({controller.display_endpoint})"
        if args.group:
            source_label += f" [组: {args.group}]"

    nodes = filter_nodes(nodes, include_pattern=args.filter, exclude_pattern=args.exclude)
    if not nodes:
        raise NodesError("没有找到可测试的代理节点。", exit_code=1)

    if args.dry_run:
        plan = {
            "source": source_label,
            "targets": [{"key": t["key"], "label": t["label"], "url": t["url"]} for t in targets],
            "node_count": len(nodes),
            "nodes": [n["name"] for n in nodes],
        }
        if args.json:
            print(json.dumps(plan, ensure_ascii=False, indent=2))
        else:
            print(f"[演练] 节点来源：{source_label}")
            print("[演练] 测试目标：" + "，".join(f"{t['label']} ({t['url']})" for t in targets))
            print(f"[演练] 将测试 {len(nodes)} 个节点：")
            for n in nodes:
                print(f"  - {n['name']} ({n['type']})")
        return 0

    results_by_idx = [{} for _ in nodes]
    tasks = [(idx, target) for idx in range(len(nodes)) for target in targets]
    worker_count = min(args.concurrency, len(tasks))
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        future_map = {
            pool.submit(probe_single_target, nodes[idx], target, mode, controller, args.timeout): (idx, target["key"])
            for idx, target in tasks
        }
        for fut in as_completed(future_map):
            idx, target_key = future_map[fut]
            results_by_idx[idx][target_key] = fut.result()

    rows = [
        summarize_node(node, targets, results_by_idx[idx])
        for idx, node in enumerate(nodes)
    ]

    sorted_rows = sort_results(rows)
    total_all_ok = sum(1 for r in sorted_rows if r["all_ok"])
    total_any_ok = sum(1 for r in sorted_rows if r["ok_count"] > 0)
    shown_rows = [r for r in sorted_rows if r["all_ok"]] if args.only_available else sorted_rows
    if args.top > 0:
        shown_rows = shown_rows[:args.top]

    summary = {
        "tested": len(sorted_rows),
        "shown": len(shown_rows),
        "all_ok": total_all_ok,
        "any_ok": total_any_ok,
    }

    if args.json:
        output = {
            "source": source_label,
            "targets": [{"key": t["key"], "label": t["label"], "url": t["url"]} for t in targets],
            "summary": summary,
            "nodes": shown_rows,
        }
        print(json.dumps(output, ensure_ascii=False, indent=2))
    else:
        print(format_table(shown_rows, targets, source_label, summary))

    if args.only_available:
        return 0 if total_all_ok > 0 else 1
    return 0 if total_any_ok > 0 else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except NodesError as exc:
        print(f"[失败] {exc}", file=sys.stderr)
        sys.exit(exc.exit_code)
    except KeyboardInterrupt:
        print("\n[失败] 已取消测试。", file=sys.stderr)
        sys.exit(130)
