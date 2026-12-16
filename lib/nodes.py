#!/usr/bin/env python3
"""测试多个代理节点到 Google、OpenAI、Claude 的连通性，并按可用性排序。"""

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
DEFAULT_TABLE_LIMIT = 20

ANSI_RESET = "\033[0m"
ANSI_BOLD = "\033[1m"
ANSI_DIM = "\033[2m"
ANSI_GREEN = "\033[32m"
ANSI_YELLOW = "\033[33m"
ANSI_RED = "\033[31m"
ANSI_CYAN = "\033[36m"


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

    def request_json(self, method, path, body_obj=None, timeout=None):
        headers = {"Accept": "application/json"}
        body_bytes = None
        if body_obj is not None:
            body_bytes = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.secret:
            headers["Authorization"] = f"Bearer {self.secret}"
        conn = self._open(timeout=timeout)
        try:
            conn.request(method, self.base_path + path, body=body_bytes, headers=headers)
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

    def get_json(self, path, timeout=None):
        return self.request_json("GET", path, timeout=timeout)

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
            raise NodesError(
                f"无法连接代理客户端（{self.display_endpoint}）：{exc}\n"
                "提示：请确认 Clash Verge / Mihomo 已启动，或改用 --node http://127.0.0.1:7897 测试单个代理端口。",
                exit_code=1,
            ) from exc
        if status == 401:
            raise NodesError(
                "代理客户端控制器需要密钥认证。\n"
                "请使用 --secret <密钥> 或设置环境变量 CODEX_NETWORK_CONTROLLER_SECRET。",
                exit_code=1,
            )
        if status != 200 or not isinstance(payload, dict) or "proxies" not in payload:
            raise NodesError(f"无法读取代理节点列表（HTTP {status}）。", exit_code=1)
        return payload["proxies"]

    def select_proxy(self, group_name, node_name):
        path = f"/proxies/{urllib.parse.quote(group_name, safe='')}"
        try:
            status, payload = self.request_json("PUT", path, body_obj={"name": node_name}, timeout=5.0)
        except (OSError, http.client.HTTPException) as exc:
            raise NodesError(f"切换节点失败：{exc}", exit_code=1) from exc
        if status not in (200, 204):
            message = payload.get("message", f"HTTP {status}") if isinstance(payload, dict) else f"HTTP {status}"
            raise NodesError(f"无法将代理组「{group_name}」切换至「{node_name}」：{message}", exit_code=1)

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
        return ControllerClient(explicit_endpoint, secret=secret)

    for endpoint in candidate_controllers():
        try:
            client = ControllerClient(endpoint, secret=secret, timeout=2.0)
            if client.check_version():
                return client
        except (OSError, NodesError):
            continue
    raise NodesError(
        "未检测到正在运行的 Clash Verge / Mihomo 代理客户端。\n"
        "你可以：\n"
        "  1. 先启动 Clash Verge / Mihomo 后重试；\n"
        "  2. 用 --controller http://127.0.0.1:9097 指定外部控制地址；\n"
        "  3. 用 --node http://127.0.0.1:7897 直接测试单个代理端口。",
        exit_code=1,
    )


def is_real_node(info):
    return isinstance(info, dict) and info.get("type", "") not in NON_NODE_TYPES


def detect_primary_selector(proxies, preferred_group="", target_node=""):
    """自动识别用于查看当前节点和切换节点的主 Selector 代理组。"""
    if preferred_group:
        info = proxies.get(preferred_group)
        if isinstance(info, dict) and info.get("type") == "Selector":
            members = info.get("all") or []
            if not target_node or target_node in members:
                return preferred_group, info.get("now", "")
        return "", ""

    candidates = []
    for name, info in proxies.items():
        if not isinstance(info, dict) or info.get("type") != "Selector":
            continue
        members = info.get("all") or []
        if target_node and target_node not in members:
            continue
        real_count = sum(1 for member in members if is_real_node(proxies.get(member)))
        if real_count == 0 and not target_node:
            continue
        now_name = info.get("now", "")
        now_is_real = 1 if is_real_node(proxies.get(now_name)) else 0
        not_global = 1 if name != "GLOBAL" else 0
        candidates.append((not_global, now_is_real, real_count, name, now_name))

    if not candidates:
        return "", ""
    candidates.sort(key=lambda item: (-item[0], -item[1], -item[2], item[3]))
    _, _, _, best_group, current_now = candidates[0]
    return best_group, current_now


def extract_controller_nodes(proxies, group_name=""):
    """从 /proxies 响应中提取实际代理节点列表。"""
    if group_name:
        if group_name not in proxies:
            available_groups = [
                name for name, info in proxies.items()
                if isinstance(info, dict) and info.get("type") == "Selector"
            ]
            hint = f"（可用代理组：{', '.join(available_groups[:8])}）" if available_groups else ""
            raise NodesError(f"找不到代理组「{group_name}」{hint}", exit_code=2)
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
        if not is_real_node(info):
            continue
        nodes.append({"name": name, "type": info.get("type") or "Proxy"})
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
                    f"未知目标「{token}」；可选值为 google、openai、claude 或 all。",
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


def use_color_output(no_color_flag=False):
    if no_color_flag or os.environ.get("NO_COLOR"):
        return False
    return sys.stdout.isatty()


def colorize(text, color_code, enabled):
    if not enabled or not color_code:
        return text
    return f"{color_code}{text}{ANSI_RESET}"


def latency_color(ms):
    if ms < 300:
        return ANSI_GREEN
    if ms < 800:
        return ANSI_YELLOW
    return ANSI_RED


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


class ProgressPrinter:
    """在终端上实时展示测速进度，完成后自动清理进度行。"""

    def __init__(self, total_nodes, total_probes, enabled):
        self.total_nodes = total_nodes
        self.total_probes = total_probes
        self.enabled = enabled
        self.last_len = 0

    def update(self, done_probes, done_nodes, ok_nodes):
        if not self.enabled or self.total_probes <= 0:
            return
        bar_width = 16
        filled = int(bar_width * done_probes / self.total_probes)
        bar = "█" * filled + "░" * (bar_width - filled)
        pct = int(100 * done_probes / self.total_probes)
        line = (
            f"测速中 [{bar}] {pct:3d}%  "
            f"节点 {done_nodes}/{self.total_nodes}  全通 {ok_nodes}"
        )
        pad = " " * max(self.last_len - display_width(line), 0)
        sys.stderr.write(f"\r{line}{pad}")
        sys.stderr.flush()
        self.last_len = display_width(line)

    def clear(self):
        if not self.enabled or self.last_len == 0:
            return
        sys.stderr.write("\r" + (" " * self.last_len) + "\r")
        sys.stderr.flush()
        self.last_len = 0


def format_table(
    rows,
    targets,
    source_label,
    summary,
    active_node="",
    active_group="",
    truncated_default=False,
    color=False,
    show_switch_hint=False,
):
    """渲染清晰易读的终端表格输出。"""
    lines = [
        f"节点来源：{source_label}",
        "测试目标：" + "、".join(t["label"] for t in targets),
    ]
    if active_node:
        group_note = f"（代理组：{active_group}）" if active_group else ""
        lines.append(f"当前使用：★ {active_node}{group_note}")
    lines.append("")

    if not rows:
        lines.append("没有符合条件的可用节点。")
        return "\n".join(lines)

    display_names = [
        f"★ {r['name']}" if active_node and r["name"] == active_node else r["name"]
        for r in rows
    ]
    name_col_width = min(max([display_width("节点")] + [display_width(n) for n in display_names]), 36)
    header = [
        pad_left("排名", 4),
        pad_right("节点", name_col_width),
        pad_left("可用", 5),
        pad_left("均延迟", 8),
    ]
    for t in targets:
        header.append(pad_left(t["label"], 10))
    header_line = "  ".join(header)
    lines.append(colorize(header_line, ANSI_BOLD, color))
    lines.append(colorize("-" * display_width(header_line), ANSI_DIM, color))

    for idx, (row, disp_name) in enumerate(zip(rows, display_names), start=1):
        avail_raw = f"{row['ok_count']}/{row['total_targets']}"
        if row["all_ok"]:
            avail_cell = colorize(pad_left(avail_raw, 5), ANSI_GREEN, color)
        elif row["ok_count"] > 0:
            avail_cell = colorize(pad_left(avail_raw, 5), ANSI_YELLOW, color)
        else:
            avail_cell = colorize(pad_left(avail_raw, 5), ANSI_RED, color)

        if row["avg_ms"] is not None:
            avg_cell = colorize(pad_left(f"{row['avg_ms']}ms", 8), latency_color(row["avg_ms"]), color)
        else:
            avg_cell = colorize(pad_left("-", 8), ANSI_DIM, color)

        name_cell = pad_right(truncate_display(disp_name, name_col_width), name_col_width)
        if active_node and row["name"] == active_node:
            name_cell = colorize(name_cell, ANSI_CYAN, color)

        cols = [
            pad_left(str(idx), 4),
            name_cell,
            avail_cell,
            avg_cell,
        ]
        for t in targets:
            res = row["results"][t["key"]]
            if res["ok"]:
                cell_text = pad_left(f"{res['delay_ms']}ms", 10)
                cols.append(colorize(cell_text, latency_color(res["delay_ms"]), color))
            else:
                cols.append(colorize(pad_left("✗ 不可用", 10), ANSI_RED, color))
        lines.append("  ".join(cols))

    lines.append("")
    if len(targets) == 1:
        summary_text = (
            f"统计：共测试 {summary['tested']} 个节点，展示 {summary['shown']} 个；"
            f"可用 {summary['all_ok']} 个。"
        )
    else:
        summary_text = (
            f"统计：共测试 {summary['tested']} 个节点，展示 {summary['shown']} 个；"
            f"全通 {summary['all_ok']} 个，部分/单目标可用 {summary['any_ok']} 个。"
        )
    if truncated_default:
        summary_text += "（加 --all 查看全部）"
    lines.append(summary_text)

    best = rows[0] if rows and rows[0]["ok_count"] > 0 else None
    if best:
        rec = f"推荐节点：{best['name']}（可用 {best['ok_count']}/{best['total_targets']}，均延迟 {best['avg_ms']}ms）"
        lines.append(colorize(rec, ANSI_GREEN + ANSI_BOLD, color))
        if show_switch_hint:
            lines.append(colorize("提示：加 --pick 可按序号直接切换，或加 --use 自动切换至第 1 名。", ANSI_DIM, color))

    return "\n".join(lines)


def run_interactive_wizard(args):
    """引导式交互：只需按回车即可完成测速与切节点。"""
    print("== 节点测速向导（直接回车使用默认项）==", file=sys.stderr)
    print("  1) 全部（Google + OpenAI + Claude）[默认]", file=sys.stderr)
    print("  2) 仅测 OpenAI", file=sys.stderr)
    print("  3) 仅测 Claude", file=sys.stderr)
    print("  4) 仅测 Google", file=sys.stderr)
    print("  5) OpenAI + Claude", file=sys.stderr)
    try:
        choice = input("请选择要测试的服务 [1-5]：").strip() or "1"
    except EOFError as exc:
        raise NodesError("输入已结束，已取消交互向导。", exit_code=1) from exc
    mapping = {
        "1": ["all"],
        "2": ["openai"],
        "3": ["claude"],
        "4": ["google"],
        "5": ["openai,claude"],
    }
    if choice not in mapping:
        raise NodesError(f"无效选项「{choice}」，请输入 1–5。", exit_code=2)
    args.target = mapping[choice]

    try:
        only_ok = input("只看全部可用的节点？[Y/n]：").strip().lower()
    except EOFError as exc:
        raise NodesError("输入已结束，已取消交互向导。", exit_code=1) from exc
    args.only_available = only_ok not in ("n", "no")
    args.pick = True


def prompt_pick_and_switch(shown_rows, controller, proxies, preferred_group):
    """让用户按排名序号选择并切换 Clash/Mihomo 节点。"""
    selectable = [row for row in shown_rows if row["ok_count"] > 0]
    if not selectable:
        return None
    while True:
        try:
            raw = input("\n输入排名序号直接切换节点（回车选第 1 名，q 退出不切换）：").strip().lower()
        except EOFError:
            return None
        if raw in ("q", "quit", "exit", "n"):
            return None
        if raw == "":
            rank = 1
        elif raw.isdecimal() and len(raw) <= len(str(len(shown_rows))):
            rank = int(raw)
        else:
            print(f"请输入 1–{len(shown_rows)} 之间的数字，或输入 q 退出。", file=sys.stderr)
            continue
        if not (1 <= rank <= len(shown_rows)):
            print(f"序号超出范围，请输入 1–{len(shown_rows)}。", file=sys.stderr)
            continue
        chosen = shown_rows[rank - 1]
        if not chosen["ok_count"]:
            print("该节点未通过任何目标的测试，请重新选择。", file=sys.stderr)
            continue
        group_name, _ = detect_primary_selector(proxies, preferred_group=preferred_group, target_node=chosen["name"])
        if not group_name:
            raise NodesError(
                f"未找到包含节点「{chosen['name']}」的可切换代理组，请使用 --group 指定代理组名称。",
                exit_code=1,
            )
        controller.select_proxy(group_name, chosen["name"])
        return {"group": group_name, "node": chosen["name"]}


def build_parser():
    examples = (
        "常用示例：\n"
        "  ./codex-network nodes                   一键测速（Google + OpenAI + Claude）并排序\n"
        "  ./codex-network nodes openai            仅测试 OpenAI 可用节点\n"
        "  ./codex-network nodes openai claude     测试 OpenAI + Claude 可用节点\n"
        "  ./codex-network nodes -i                交互向导：选择服务 → 测速 → 按序号切节点\n"
        "  ./codex-network nodes --use             测速后自动切换至最快的可用节点\n"
        "  ./codex-network nodes --filter \"日本|美国\" --only-available\n"
    )
    parser = argparse.ArgumentParser(
        prog="./codex-network nodes",
        description="并发测试多个代理节点到 Google、OpenAI、Claude 的连通性，并按可用性和延迟排序。",
        epilog=examples,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "targets_pos",
        nargs="*",
        metavar="目标",
        help="可选快捷目标：google、openai、claude、all（默认：all）",
    )

    common = parser.add_argument_group("常用选项")
    common.add_argument(
        "-i",
        "--interactive",
        action="store_true",
        help="进入交互向导（无需记参数，支持测完直接按序号切换节点）",
    )
    common.add_argument(
        "-t",
        "--target",
        action="append",
        help="指定测试目标：google、openai、claude、all（可逗号分隔）",
    )
    common.add_argument(
        "--only-available",
        action="store_true",
        help="只显示全部目标均可用的节点",
    )
    common.add_argument(
        "--pick",
        action="store_true",
        help="测速后按排名序号交互切换 Clash/Mihomo 节点",
    )
    common.add_argument(
        "--use",
        action="store_true",
        help="测速后自动将 Clash/Mihomo 切换至第 1 名可用节点",
    )
    common.add_argument(
        "--top",
        type=int,
        default=0,
        help=f"只显示前 N 名节点（终端默认前 {DEFAULT_TABLE_LIMIT} 名）",
    )
    common.add_argument(
        "--all",
        action="store_true",
        help="在终端展示全部节点（不截断前 20 名）",
    )
    common.add_argument(
        "--filter",
        default="",
        help="只测试名称匹配该关键词/正则的节点（如 \"美国|日本\"）",
    )
    common.add_argument(
        "--exclude",
        default="",
        help="排除名称匹配该关键词/正则的节点",
    )

    advanced = parser.add_argument_group("高级选项（控制器 / 自定义代理 / 脚本集成）")
    advanced.add_argument(
        "--controller",
        default="",
        help="指定 Clash/Mihomo 控制器地址（Unix socket 或 http://host:port）",
    )
    advanced.add_argument(
        "--secret",
        default=os.environ.get("CODEX_NETWORK_CONTROLLER_SECRET", ""),
        help="控制器密钥（或设置环境变量 CODEX_NETWORK_CONTROLLER_SECRET）",
    )
    advanced.add_argument(
        "--group",
        default="",
        help="仅测试并切换指定 Clash/Mihomo 代理组内的节点",
    )
    advanced.add_argument(
        "--nodes-file",
        default="",
        help="独立代理节点列表文件（每行 '名称=http://host:port' 或 'http://host:port'）",
    )
    advanced.add_argument(
        "--node",
        action="append",
        default=[],
        help="直接指定独立代理节点（如 http://127.0.0.1:7897，可重复）",
    )
    advanced.add_argument(
        "--timeout",
        type=int,
        default=5000,
        help="单次探测超时毫秒数（500–60000，默认 5000）",
    )
    advanced.add_argument(
        "--concurrency",
        type=int,
        default=16,
        help="并发探测线程数（1–64，默认 16）",
    )
    advanced.add_argument(
        "--google-url",
        default="",
        help="覆盖 Google 探测地址（HTTPS）",
    )
    advanced.add_argument(
        "--openai-url",
        default="",
        help="覆盖 OpenAI 探测地址（HTTPS）",
    )
    advanced.add_argument(
        "--claude-url",
        default="",
        help="覆盖 Claude 探测地址（HTTPS）",
    )
    advanced.add_argument(
        "--json",
        action="store_true",
        help="以 JSON 格式输出结果",
    )
    advanced.add_argument(
        "--no-color",
        action="store_true",
        help="关闭终端彩色输出",
    )
    advanced.add_argument(
        "--no-progress",
        action="store_true",
        help="关闭实时进度条",
    )
    advanced.add_argument(
        "--dry-run",
        action="store_true",
        help="只查看将要测试的节点和目标，不发起网络探测或切换",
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
    if args.use and (args.pick or args.interactive):
        raise NodesError("--use 不能与 --pick 或 --interactive 同时使用。", exit_code=2)
    if args.interactive and args.json:
        raise NodesError("--interactive 不能与 --json 同时使用。", exit_code=2)
    if args.pick and args.json:
        raise NodesError("--pick 不能与 --json 同时使用。", exit_code=2)

    if args.interactive:
        run_interactive_wizard(args)

    combined_targets = list(args.targets_pos or []) + list(args.target or [])
    targets = parse_targets(
        combined_targets,
        {
            "google": args.google_url,
            "openai": args.openai_url,
            "claude": args.claude_url,
        },
    )

    use_explicit = bool(args.nodes_file or args.node)
    if use_explicit and (args.controller or args.group):
        raise NodesError("--nodes-file/--node 不能与 --controller/--group 同时使用。", exit_code=2)
    if use_explicit and (args.use or args.pick):
        raise NodesError("独立代理列表模式不支持自动切换节点（--use/--pick 仅用于 Clash/Mihomo 控制器模式）。", exit_code=2)

    controller = None
    proxies = {}
    active_group = ""
    active_node = ""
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
        active_group, active_node = detect_primary_selector(proxies, preferred_group=args.group)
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
            if args.use:
                print("[演练] 测速后将自动切换至排名第 1 的可用节点（演练模式不执行切换）。")
        return 0

    results_by_idx = [{} for _ in nodes]
    tasks = [(idx, target) for idx in range(len(nodes)) for target in targets]
    worker_count = min(args.concurrency, len(tasks))
    show_progress = (not args.json) and (not args.no_progress) and sys.stderr.isatty()
    progress = ProgressPrinter(len(nodes), len(tasks), enabled=show_progress)
    done_probes = 0
    done_nodes = 0
    ok_nodes = 0
    target_count = len(targets)

    progress.update(0, 0, 0)
    try:
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            future_map = {
                pool.submit(probe_single_target, nodes[idx], target, mode, controller, args.timeout): (idx, target["key"])
                for idx, target in tasks
            }
            for fut in as_completed(future_map):
                idx, target_key = future_map[fut]
                results_by_idx[idx][target_key] = fut.result()
                done_probes += 1
                if len(results_by_idx[idx]) == target_count:
                    done_nodes += 1
                    if all(item["ok"] for item in results_by_idx[idx].values()):
                        ok_nodes += 1
                progress.update(done_probes, done_nodes, ok_nodes)
    finally:
        progress.clear()

    rows = [
        summarize_node(node, targets, results_by_idx[idx])
        for idx, node in enumerate(nodes)
    ]

    sorted_rows = sort_results(rows)
    total_all_ok = sum(1 for r in sorted_rows if r["all_ok"])
    total_any_ok = sum(1 for r in sorted_rows if r["ok_count"] > 0)
    filtered_rows = [r for r in sorted_rows if r["all_ok"]] if args.only_available else sorted_rows

    truncated_default = False
    if args.top > 0:
        shown_rows = filtered_rows[:args.top]
    elif not args.json and not args.all and len(filtered_rows) > DEFAULT_TABLE_LIMIT:
        shown_rows = filtered_rows[:DEFAULT_TABLE_LIMIT]
        truncated_default = True
    else:
        shown_rows = filtered_rows

    summary = {
        "tested": len(sorted_rows),
        "shown": len(shown_rows),
        "all_ok": total_all_ok,
        "any_ok": total_any_ok,
    }

    switched = None
    if args.use and shown_rows and shown_rows[0]["ok_count"] > 0:
        best_node = shown_rows[0]["name"]
        group_name, _ = detect_primary_selector(proxies, preferred_group=args.group, target_node=best_node)
        if not group_name:
            raise NodesError(
                f"未找到包含节点「{best_node}」的可切换代理组，请使用 --group 指定代理组名称。",
                exit_code=1,
            )
        controller.select_proxy(group_name, best_node)
        switched = {"group": group_name, "node": best_node}
        active_group = group_name
        active_node = best_node

    if args.json:
        output = {
            "source": source_label,
            "targets": [{"key": t["key"], "label": t["label"], "url": t["url"]} for t in targets],
            "summary": summary,
            "nodes": shown_rows,
        }
        if switched:
            output["switched"] = switched
        print(json.dumps(output, ensure_ascii=False, indent=2))
    else:
        color = use_color_output(args.no_color)
        show_switch_hint = (mode == "controller") and (not args.use) and (not args.pick)
        print(
            format_table(
                shown_rows,
                targets,
                source_label,
                summary,
                active_node=active_node,
                active_group=active_group,
                truncated_default=truncated_default,
                color=color,
                show_switch_hint=show_switch_hint,
            )
        )
        if switched:
            msg = f"已自动切换：代理组「{switched['group']}」 → {switched['node']}"
            print(colorize(msg, ANSI_CYAN + ANSI_BOLD, color))
        elif args.pick and shown_rows:
            picked = prompt_pick_and_switch(shown_rows, controller, proxies, preferred_group=args.group)
            if picked:
                msg = f"已切换：代理组「{picked['group']}」 → {picked['node']}"
                print(colorize(msg, ANSI_CYAN + ANSI_BOLD, color))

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
