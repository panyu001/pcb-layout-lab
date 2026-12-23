# -*- coding: utf-8 -*-
"""嘉立创EDA 连接与 PCB 数据读取。

主要数据来源：
1. 嘉立创EDA 专业版原生 CLI —— 调用客户端自带的 lceda-pro / easyeda-pro 命令读取当前 PCB；
2. 本地项目备份 —— 解析 online-projects-backup 中的 .epru 项目源码；
3. 导入 JSON 文件 —— 解析专业版读取结果或标准版 PCB JSON。
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import tempfile
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from pcb_model import (
    MIL_TO_MM,
    PX_TO_MM,
    Component,
    Pad,
    PcbBoard,
    Track,
    Via,
    update_component_bbox,
)

BRIDGE_PORT_START = 49620
BRIDGE_PORT_END = 49629
SERVICE_ID = "easyeda-bridge"

# --------------------------------------------------------------------------- #
# 嘉立创EDA 原生 CLI（easyeda-pro / lceda-pro）
# --------------------------------------------------------------------------- #

CLI_EXE_NAMES = ("easyeda-pro", "lceda-pro")
CLI_INSTALL_DIRS = (
    r"C:\Program Files\EasyEDA-Pro",
    r"C:\Program Files (x86)\EasyEDA-Pro",
    r"C:\Program Files\lceda-pro",
    r"C:\Program Files (x86)\lceda-pro",
    os.path.expandvars(r"%LOCALAPPDATA%\Programs\EasyEDA-Pro"),
    os.path.expandvars(r"%LOCALAPPDATA%\Programs\lceda-pro"),
)
CLI_CTX_ENV = "LCEDA_CLI_CTX"
CLI_APP_NAMES = ("JLCEDA Pro", "EasyEDA Pro", "JLCEDA_Pro", "EasyEDA_Pro", "client.pro.lceda.cn")
CLI_DATA_DIR_NAMES = ("LCEDA-Pro", "EasyEDA-Pro")


class EasyEDAError(RuntimeError):
    """EasyEDA 连接或读取失败。"""


class EasyEDACli:
    """嘉立创EDA 专业版原生命令行客户端封装。

    优先直接调用官方可执行文件（easyeda-pro / lceda-pro）；
    若找不到可执行文件，则回退到客户端自带的 resources/app/cli-node.js，
    通过 LCEDA_CLI_CTX 环境变量还原 Electron 入口注入的上下文。
    """

    def __init__(self, exe_path: str | None = None):
        self.exe_path = exe_path or ""
        self.node_cli: str | None = None
        self.user_data_dir: str | None = None
        self.bin_name: str = "easyeda-pro"
        self.version: str = ""
        self._ctx_cache: dict[str, Any] | None = None

    # ------------------------------------------------------------------ #
    # 发现
    # ------------------------------------------------------------------ #

    @classmethod
    def detect(cls) -> "EasyEDACli | None":
        """自动探测本机的嘉立创EDA CLI。

        优先使用客户端内置的 cli-node.js（以 Node 模式运行，stdout 为纯 JSON，
        最适合程序化调用）；找不到时回退到 easyeda-pro / lceda-pro 可执行文件。
        """
        for folder in CLI_INSTALL_DIRS:
            if not os.path.isdir(folder):
                continue
            node_cli = cls._find_node_cli(folder)
            if node_cli:
                cli = cls("")
                cli.node_cli = node_cli
                cli.user_data_dir = cls._find_user_data(folder)
                cli.bin_name = cls._detect_bin_name(folder)
                cli.version = cls._read_version(folder)
                return cli
        for name in CLI_EXE_NAMES:
            found = shutil.which(name)
            if found:
                cli = cls(found)
                cli.bin_name = os.path.splitext(os.path.basename(found))[0]
                return cli
        for folder in CLI_INSTALL_DIRS:
            if not os.path.isdir(folder):
                continue
            for name in CLI_EXE_NAMES:
                exe = os.path.join(folder, f"{name}.exe")
                if os.path.isfile(exe):
                    cli = cls(exe)
                    cli.bin_name = name
                    cli.user_data_dir = cls._find_user_data(folder)
                    cli.version = cls._read_version(folder)
                    return cli
        return None

    @staticmethod
    def _detect_bin_name(folder: str) -> str:
        for name in CLI_EXE_NAMES:
            if os.path.isfile(os.path.join(folder, f"{name}.exe")):
                return name
        return "easyeda-pro"

    @staticmethod
    def _find_node_cli(folder: str) -> str | None:
        candidate = os.path.join(folder, "resources", "app", "cli-node.js")
        return candidate if os.path.isfile(candidate) else None

    @staticmethod
    def _find_user_data(folder: str) -> str | None:
        """定位 Electron userData 目录（app.setPath("userData", ...) 的目标）。"""
        local = os.path.expandvars(r"%LOCALAPPDATA%")
        for data_name in CLI_DATA_DIR_NAMES:
            base = os.path.join(local, data_name)
            if not os.path.isdir(base):
                continue
            for entry in os.listdir(base):
                if entry.startswith("cache.") and entry.endswith(".3"):
                    path = os.path.join(base, entry)
                    if os.path.isdir(path):
                        return path
            if os.path.isdir(base):
                return base
        return None

    @staticmethod
    def _read_version(folder: str) -> str:
        for rel in (os.path.join("resources", "app", "package.json"),):
            path = os.path.join(folder, rel)
            if os.path.isfile(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        return str(json.load(f).get("version") or "")
                except OSError:
                    pass
        return ""

    # ------------------------------------------------------------------ #
    # 执行
    # ------------------------------------------------------------------ #

    def _command(self, args: list[str], extra_env: dict[str, str] | None = None) -> tuple[list[str], dict[str, str]]:
        env = dict(os.environ)
        if extra_env:
            env.update(extra_env)
        if self.exe_path:
            return [self.exe_path] + args, env
        if not self.node_cli:
            raise EasyEDAError("未找到嘉立创EDA CLI（easyeda-pro / lceda-pro）")
        node = shutil.which("node")
        if not node:
            raise EasyEDAError("未找到 node，无法以 Node 模式运行客户端内置 CLI")
        env.update(self._cli_context())
        return [node, self.node_cli] + args, env

    def _cli_context(self) -> dict[str, str]:
        """构造 LCEDA_CLI_CTX（Electron 入口注入的等价上下文）。"""
        if self._ctx_cache:
            return self._ctx_cache
        if not self.user_data_dir:
            raise EasyEDAError("无法定位嘉立创EDA 用户数据目录")
        folder = os.path.dirname(os.path.dirname(os.path.dirname(self.node_cli or "")))
        version = self._read_version(folder)
        # 先按管道是否存在筛选候选端点，避免对未运行的客户端反复尝试
        candidates: list[tuple[str, str]] = []
        for app_name in CLI_APP_NAMES:
            for candidate in self._endpoint_candidates(app_name):
                candidates.append((app_name, candidate))
        live = [(n, c) for n, c in candidates if os.path.exists(f"\\\\.\\pipe\\{c}")]
        if not live:
            raise EasyEDAError(
                "未检测到正在运行的嘉立创EDA 专业版客户端（未找到本地通信管道），请先启动桌面客户端"
            )
        errors: list[str] = []
        for app_name, candidate in live:
            ctx = {
                "endpointName": candidate,
                "version": version,
                "identity": {
                    "name": app_name,
                    "version": version,
                    "binName": self.bin_name,
                },
                "onlineService": "https://pro.lceda.cn",
                "userDataDir": self.user_data_dir,
                "entryArgs": [],
                "logPath": os.path.join(self.user_data_dir, "logs", "cli.log"),
            }
            env = {CLI_CTX_ENV: json.dumps(ctx)}
            try:
                probe = self._raw(["doctor"], env)
            except EasyEDAError as exc:
                errors.append(str(exc))
                continue
            if probe.get("ok") and (probe.get("value") or {}).get("connected"):
                self._ctx_cache = env
                self.version = version
                return env
            errors.append("doctor 返回未连接")
        detail = errors[-1] if errors else "客户端未响应"
        raise EasyEDAError(
            "未能连接到正在运行的嘉立创EDA 专业版客户端，请先启动客户端再重试。" + f"（{detail}）"
        )

    def _endpoint_candidates(self, app_name: str) -> list[str]:
        import hashlib

        stem = app_name.replace(" ", "")
        digest = hashlib.sha256(self.user_data_dir.encode("utf-8")).hexdigest()[:8]
        return [f"{stem}{digest}"]

    def _raw(self, args: list[str], extra_env: dict[str, str] | None = None) -> dict:
        if self.exe_path:
            cmd = [self.exe_path] + args
            cmd_env = dict(os.environ)
        else:
            node = shutil.which("node")
            if not node or not self.node_cli:
                raise EasyEDAError("未找到嘉立创EDA CLI（easyeda-pro / lceda-pro）")
            cmd = [node, self.node_cli] + args
            cmd_env = dict(os.environ)
        if extra_env:
            cmd_env.update(extra_env)
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=180, env=cmd_env, encoding="utf-8",
                errors="replace",
            )
        except FileNotFoundError as exc:
            raise EasyEDAError(f"无法执行 CLI：{cmd[0]}") from exc
        except PermissionError as exc:
            raise EasyEDAError(
                f"执行 CLI 被系统拒绝（权限不足）：{cmd[0]}。请改用客户端内置的 Node 模式 CLI"
            ) from exc
        except OSError as exc:
            raise EasyEDAError(f"执行 CLI 失败：{exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise EasyEDAError(f"CLI 执行超时：{' '.join(args)}") from exc
        out = (proc.stdout or "").strip()
        if not out:
            err = (proc.stderr or "").strip() or f"退出码 {proc.returncode}"
            raise EasyEDAError(f"CLI 无输出：{err}")
        try:
            return json.loads(out)
        except json.JSONDecodeError as exc:
            raise EasyEDAError(f"CLI 返回非 JSON 内容：{out[:200]}") from exc

    def run(self, args: list[str], timeout: int = 180) -> Any:
        """执行 CLI 命令并返回 envelope 中的 value。"""
        env = None
        if not self.exe_path and self.node_cli:
            env = self._cli_context()
        cmd, cmd_env = self._command(args, env)
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout, env=cmd_env,
                encoding="utf-8", errors="replace",
            )
        except FileNotFoundError as exc:
            raise EasyEDAError(f"无法执行 CLI：{cmd[0]}") from exc
        except PermissionError as exc:
            raise EasyEDAError(
                f"执行 CLI 被系统拒绝（权限不足）：{cmd[0]}。请改用客户端内置的 Node 模式 CLI"
            ) from exc
        except OSError as exc:
            raise EasyEDAError(f"执行 CLI 失败：{exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise EasyEDAError(f"CLI 执行超时：{' '.join(args)}") from exc
        out = (proc.stdout or "").strip()
        if not out:
            err = (proc.stderr or "").strip() or f"退出码 {proc.returncode}"
            raise EasyEDAError(f"CLI 无输出：{err}")
        try:
            envelope = json.loads(out)
        except json.JSONDecodeError as exc:
            raise EasyEDAError(f"CLI 返回非 JSON 内容：{out[:200]}") from exc
        if not envelope.get("ok"):
            error = envelope.get("error") or {}
            raise EasyEDAError(error.get("message") or json.dumps(envelope, ensure_ascii=False)[:200])
        return envelope.get("value")

    # ------------------------------------------------------------------ #
    # 具体命令
    # ------------------------------------------------------------------ #

    def doctor(self) -> dict:
        value = self.run(["doctor"], timeout=60) or {}
        return value if isinstance(value, dict) else {}

    def session_list(self) -> list[dict]:
        value = self.run(["session", "list"], timeout=60) or []
        return value if isinstance(value, list) else []

    def open_session(self, path: str | None = None, headless: bool = False) -> dict:
        args = ["open"]
        if path:
            args += ["--path", path]
        if headless:
            args += ["--headless", "true"]
        value = self.run(args, timeout=180) or {}
        return value if isinstance(value, dict) else {}

    def close_session(self, session_id: str, destroy: bool = False) -> Any:
        args = ["session", "close", "--session", session_id]
        if destroy:
            args.append("--destroy")
        return self.run(args, timeout=90)

    def mode_query(self) -> dict:
        value = self.run(["mode", "query"], timeout=60) or {}
        return value if isinstance(value, dict) else {}

    def invoke(
        self,
        session_id: str,
        code: str | None = None,
        code_file: str | None = None,
        args: dict | None = None,
        timeout_ms: int = 120000,
    ) -> Any:
        """在指定会话中执行 JS 代码并返回其 value。"""
        cmd_args = ["invoke", "--session", str(session_id), "--timeout", str(timeout_ms)]
        tmp_path = None
        try:
            if code_file:
                cmd_args += ["--code-file", code_file]
            elif code is not None:
                if len(code) > 4000:
                    # 超过内联长度限制时改用临时文件（--code-file）
                    fd, tmp_path = tempfile.mkstemp(suffix=".js", prefix="easyeda_")
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        f.write(code)
                    cmd_args += ["--code-file", tmp_path]
                else:
                    cmd_args += ["--code", code]
            else:
                raise EasyEDAError("invoke 需要 code 或 code_file")
            if args is not None:
                cmd_args += ["--args", json.dumps(args, ensure_ascii=False)]
            return self.run(cmd_args, timeout=max(60, timeout_ms // 1000 + 30))
        finally:
            if tmp_path and os.path.isfile(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass


def read_pro_pcb_cli(
    cli: EasyEDACli,
    session_id: str | None = None,
    pcb_uuid: str | None = None,
) -> PcbBoard:
    """使用原生 CLI 读取当前 PCB 布局；指定 pcb_uuid 时先切换到对应 PCB 文档。"""
    sessions = cli.session_list()
    alive = [s for s in sessions if str(s.get("status", "alive")).lower() in ("alive", "running")]
    if session_id:
        target = next((s for s in alive if s.get("sessionId") == session_id), None)
    else:
        target = next((s for s in alive if s.get("origin") == "user"), None) or (alive[0] if alive else None)
    if target is None:
        raise EasyEDAError("没有可用的编辑器会话，请先在嘉立创EDA 专业版中打开 PCB")
    code = PRO_READ_JS
    if pcb_uuid:
        code = (
            f"const __tabId = await eda.dmt_EditorControl.openDocument({json.dumps(pcb_uuid)});\n"
            "if (__tabId) await eda.dmt_EditorControl.waitForDocumentReady(__tabId, 20000);\n"
            + PRO_READ_JS
        )
    result = cli.invoke(target["sessionId"], code=code, timeout_ms=60000)
    return parse_pro_payload(result)



# --------------------------------------------------------------------------- #
# EasyEDA Pro: Run API Gateway 桥接客户端
# --------------------------------------------------------------------------- #

def _http_json(url: str, payload: dict | None = None, timeout: float = 8.0) -> dict:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers, method="POST" if data else "GET")
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
            raise EasyEDAError(parsed.get("error") or parsed.get("message") or body) from exc
        except json.JSONDecodeError:
            raise EasyEDAError(f"HTTP {exc.code}: {body}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise EasyEDAError(str(exc)) from exc


def normalize_bridge_url(address: str) -> str:
    address = (address or "").strip()
    if not address:
        address = "127.0.0.1"
    if not address.startswith(("http://", "https://")):
        address = "http://" + address
    parsed = urlparse(address)
    port = parsed.port or BRIDGE_PORT_START
    host = parsed.hostname or "127.0.0.1"
    return f"http://{host}:{port}"


def probe_bridge(address: str, timeout: float = 1.5) -> dict | None:
    """检查指定地址的桥接服务，验证服务身份。"""
    base = normalize_bridge_url(address)
    try:
        health = _http_json(base + "/health", timeout=timeout)
    except EasyEDAError:
        return None
    if health.get("service") != SERVICE_ID:
        return None
    return {"base": base, "health": health}


def discover_bridge(host: str = "127.0.0.1", timeout: float = 0.35) -> dict | None:
    """扫描 49620-49629 端口，返回已连接 EasyEDA 的桥接服务。"""
    best = None
    for port in range(BRIDGE_PORT_START, BRIDGE_PORT_END + 1):
        info = probe_bridge(f"{host}:{port}", timeout=timeout)
        if info is None:
            continue
        if info["health"].get("edaConnected"):
            return info
        if best is None:
            best = info
    return best


def list_eda_windows(base: str) -> list[dict]:
    try:
        data = _http_json(base + "/eda-windows", timeout=5.0)
        return data.get("windows", [])
    except EasyEDAError:
        return []


def select_eda_window(base: str, window_id: str) -> dict:
    return _http_json(base + "/eda-windows/select", {"windowId": window_id}, timeout=5.0)


def execute_eda(base: str, code: str, window_id: str | None = None, timeout: float = 40.0) -> Any:
    """在运行中的 EasyEDA Pro 编辑器内执行 JS 并返回结果。"""
    payload: dict[str, Any] = {"code": code}
    if window_id:
        payload["windowId"] = window_id
    resp = _http_json(base + "/execute", payload, timeout=timeout)
    if not resp.get("success"):
        raise EasyEDAError(resp.get("error") or "EasyEDA 执行失败")
    return resp.get("result")


# 在 EasyEDA Pro 编辑器进程中执行的只读脚本
PRO_READ_JS = r"""
const val = (fn, d) => { try { return fn(); } catch (e) { return d; } };
const aval = async (fn, d) => { try { return await fn(); } catch (e) { return d; } };
const num = (v, d = 0) => (typeof v === 'number' && isFinite(v)) ? v : d;
const str = (v, d = '') => (v === undefined || v === null) ? d : String(v);
const objName = (v) => {
  if (!v) return '';
  if (typeof v === 'string') return v;
  return str(v.name || v.friendlyName || v.uuid || '');
};

const project = await aval(() => eda.dmt_Project.getCurrentProjectInfo(), {}) || {};
let pcbInfo = await aval(() => eda.dmt_Pcb.getCurrentPcbInfo(), undefined);
if (!pcbInfo) {
  // CLI 会话可能未打开 PCB 页面：自动打开工程中的第一个 PCB 并等待就绪
  const pcbs = await aval(() => eda.dmt_Pcb.getAllPcbsInfo(), []) || [];
  if (pcbs.length > 0) {
    const tabId = await aval(() => eda.dmt_EditorControl.openDocument(pcbs[0].uuid), undefined);
    if (tabId) {
      await aval(() => eda.dmt_EditorControl.waitForDocumentReady(tabId, 20000), false);
    }
    pcbInfo = await aval(() => eda.dmt_Pcb.getCurrentPcbInfo(), pcbs[0]);
  }
}
const netNames = await aval(() => eda.pcb_Net.getAllNetsName(), []) || [];

const shapeInfo = (shape) => {
  let w = 0, h = 0, kind = 'RECT';
  if (Array.isArray(shape)) {
    const t = shape[0];
    const tn = String(t);
    if (tn.indexOf('ELLIPSE') >= 0 || tn === '1') kind = 'ELLIPSE';
    else if (tn.indexOf('OBLONG') >= 0 || tn === '2') kind = 'OBLONG';
    else if (tn.indexOf('POLYGON') >= 0 && tn.indexOf('COMPLEX') < 0) kind = 'POLYGON';
    else kind = 'RECT';
    w = num(shape[1]);
    h = num(shape[2]);
    if (kind === 'POLYGON' && h > 2 && h < 32 && Math.floor(h) === h) {
      w = num(shape[1]); h = w; // 正多边形以直径表示
    }
  } else if (shape && typeof shape === 'object') {
    w = num(shape.width ?? shape.w);
    h = num(shape.height ?? shape.h);
    kind = str(shape.shapeType || shape.type, 'RECT');
  }
  return { width: w, height: h, shape: kind };
};

const components = [];
const rawComps = await aval(() => eda.pcb_PrimitiveComponent.getAll(), []) || [];
for (const c of rawComps) {
  const id = str(val(() => c.getState_PrimitiveId()));
  const pads = [];
  const pins = await aval(() => c.getAllPins(), []) || [];
  for (const p of pins) {
    const s = shapeInfo(val(() => p.getState_Pad()));
    pads.push({
      id: str(val(() => p.getState_PrimitiveId())),
      parentId: id,
      number: str(val(() => p.getState_PadNumber())),
      x: num(val(() => p.getState_X())),
      y: num(val(() => p.getState_Y())),
      width: s.width,
      height: s.height,
      rotation: num(val(() => p.getState_Rotation())),
      net: str(val(() => p.getState_Net())),
      shape: s.shape,
      layer: val(() => p.getState_Layer(), 11),
    });
  }
  const padSummary = val(() => c.getState_Pads(), []) || [];
  if (pins.length === 0 && padSummary.length > 0) {
    for (const ps of padSummary) {
      pads.push({
        id: str(ps.primitiveId || ''),
        parentId: id,
        number: str(ps.padNumber || ''),
        x: num(val(() => c.getState_X())),
        y: num(val(() => c.getState_Y())),
        width: 0, height: 0, rotation: 0,
        net: str(ps.net || ''),
        shape: 'RECT', layer: 11,
      });
    }
  }
  components.push({
    id,
    designator: str(val(() => c.getState_Designator())),
    name: str(val(() => c.getState_Name())),
    footprint: objName(val(() => c.getState_Footprint())),
    x: num(val(() => c.getState_X())),
    y: num(val(() => c.getState_Y())),
    rotation: num(val(() => c.getState_Rotation())),
    layer: val(() => c.getState_Layer(), 1),
    pads,
  });
}

// 独立焊盘图元（兜底，可补齐器件关联）
const rawPads = await aval(() => eda.pcb_PrimitivePad.getAll(), []) || [];
const standalonePads = [];
for (const p of rawPads) {
  const s = shapeInfo(val(() => p.getState_Pad()));
  standalonePads.push({
    id: str(val(() => p.getState_PrimitiveId())),
    parentId: str(val(() => p.getState_ParentComponentPrimitiveId?.())),
    number: str(val(() => p.getState_PadNumber())),
    x: num(val(() => p.getState_X())),
    y: num(val(() => p.getState_Y())),
    width: s.width,
    height: s.height,
    rotation: num(val(() => p.getState_Rotation())),
    net: str(val(() => p.getState_Net())),
    shape: s.shape,
    layer: val(() => p.getState_Layer(), 11),
  });
}

const rawLines = await aval(() => eda.pcb_PrimitiveLine.getAll(), []) || [];
const tracks = [];
const outline = [];
for (const l of rawLines) {
  const item = {
    x1: num(val(() => l.getState_StartX())),
    y1: num(val(() => l.getState_StartY())),
    x2: num(val(() => l.getState_EndX())),
    y2: num(val(() => l.getState_EndY())),
    width: num(val(() => l.getState_LineWidth()), 10),
    layer: val(() => l.getState_Layer(), 1),
    net: str(val(() => l.getState_Net())),
  };
  if (String(item.layer) === '11' || String(item.layer) === 'boardOutline') {
    outline.push([item.x1, item.y1], [item.x2, item.y2]);
  } else {
    tracks.push(item);
  }
}

const rawVias = await aval(() => eda.pcb_PrimitiveVia.getAll(), []) || [];
const vias = [];
for (const v of rawVias) {
  vias.push({
    x: num(val(() => v.getState_X())),
    y: num(val(() => v.getState_Y())),
    diameter: num(val(() => v.getState_Diameter()), 24),
    hole: num(val(() => v.getState_HoleDiameter()), 12),
    net: str(val(() => v.getState_Net())),
  });
}

return {
  format: 'easyeda-pro-v1',
  project: { name: objName(project), uuid: str(project.uuid || '') },
  pcb: { name: objName(pcbInfo), uuid: str(pcbInfo.uuid || '') },
  unit: 'mil',
  nets: netNames,
  components,
  standalonePads,
  tracks,
  vias,
  outline,
};
"""


def _pad_shape_size(shape: Any) -> tuple[float, float, str]:
    if isinstance(shape, (list, tuple)) and len(shape) >= 3:
        t = str(shape[0])
        kind = "RECT"
        if "ELLIPSE" in t or t == "1":
            kind = "ELLIPSE"
        elif "OBLONG" in t or t == "2":
            kind = "OBLONG"
        elif "POLYGON" in t and "COMPLEX" not in t:
            kind = "POLYGON"
        try:
            w = float(shape[1])
            h = float(shape[2])
        except (TypeError, ValueError):
            w = h = 0.0
        if kind == "POLYGON" and 2 < h < 32 and h == int(h):
            h = w
        return w, h, kind
    if isinstance(shape, dict):
        return (
            _f(shape.get("width") or shape.get("w")),
            _f(shape.get("height") or shape.get("h")),
            str(shape.get("shapeType") or shape.get("type") or "RECT"),
        )
    return 0.0, 0.0, "RECT"


def _f(v: Any, default: float = 0.0) -> float:
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _s(v: Any, default: str = "") -> str:
    if v is None:
        return default
    if isinstance(v, dict):
        return str(v.get("name") or v.get("friendlyName") or v.get("uuid") or default)
    return str(v)


def parse_pro_payload(obj: dict) -> PcbBoard:
    """将 Pro JS 读取结果（mil、Y 向上）解析为统一模型（mm、Y 向下）。"""
    if not isinstance(obj, dict):
        raise EasyEDAError("EasyEDA 返回的数据格式不正确")
    if "components" not in obj and "standalonePads" not in obj:
        raise EasyEDAError("当前文档可能不是 PCB 文档，或 EasyEDA API 返回异常")

    board = PcbBoard(
        project=_s((obj.get("project") or {}).get("name"), "当前项目"),
        name=_s((obj.get("pcb") or {}).get("name"), "当前 PCB"),
        uuid=_s((obj.get("pcb") or {}).get("uuid")),
        source="嘉立创EDA 专业版",
    )
    k = MIL_TO_MM
    by_id: dict[str, Component] = {}

    for c in obj.get("components", []) or []:
        comp = Component(
            id=_s(c.get("id")),
            designator=_s(c.get("designator")) or "?",
            name=_s(c.get("name")),
            footprint=_s(c.get("footprint")),
            x=_f(c.get("x")) * k,
            y=-_f(c.get("y")) * k,
            rotation=-_f(c.get("rotation")),
            layer=c.get("layer", 1),
        )
        seen_pads: set[str] = set()
        for p in c.get("pads", []) or []:
            pid = _s(p.get("id"))
            if pid and pid in seen_pads:
                continue
            if pid:
                seen_pads.add(pid)
            w_mm, h_mm, shape = _pad_shape_size(p.get("shape"))
            if w_mm <= 0 and "width" in p:
                w_mm = _f(p.get("width")) * k
            if h_mm <= 0 and "height" in p:
                h_mm = _f(p.get("height")) * k
            pad = Pad(
                number=_s(p.get("number")),
                x=_f(p.get("x")) * k,
                y=-_f(p.get("y")) * k,
                width=w_mm * k,
                height=h_mm * k,
                rotation=-_f(p.get("rotation")),
                net=_s(p.get("net")),
                shape=shape,
                component=comp.designator,
                layer=p.get("layer", 11),
            )
            comp.pads.append(pad)
            board.pads.append(pad)
        update_component_bbox(comp)
        board.components.append(comp)
        if comp.id:
            by_id[comp.id] = comp

    # 用全局焊盘表补齐器件焊盘（兼容不同 Pro 版本）
    for p in obj.get("standalonePads", []) or []:
        pid = _s(p.get("id"))
        parent = by_id.get(_s(p.get("parentId")))
        if parent is None and pid:
            continue
        if parent is not None and any(pad.number == _s(p.get("number")) and pad.net == _s(p.get("net")) for pad in parent.pads):
            continue
        w_mm, h_mm, shape = _pad_shape_size(p.get("shape"))
        pad = Pad(
            number=_s(p.get("number")),
            x=_f(p.get("x")) * k,
            y=-_f(p.get("y")) * k,
            width=w_mm * k,
            height=h_mm * k,
            rotation=-_f(p.get("rotation")),
            net=_s(p.get("net")),
            shape=shape,
            component=parent.designator if parent else "",
            layer=p.get("layer", 11),
        )
        board.pads.append(pad)
        if parent is not None:
            parent.pads.append(pad)
            update_component_bbox(parent)

    for t in obj.get("tracks", []) or []:
        points = []
        if "x1" in t:
            points = [(_f(t["x1"]) * k, -_f(t["y1"]) * k), (_f(t["x2"]) * k, -_f(t["y2"]) * k)]
        elif isinstance(t.get("points"), list):
            points = [(_f(pt.get("x")) * k, -_f(pt.get("y")) * k) for pt in t["points"] if isinstance(pt, dict)]
        if len(points) >= 2:
            board.tracks.append(
                Track(points=points, width=max(_f(t.get("width"), 10) * k, 0.05),
                      layer=t.get("layer", 1), net=_s(t.get("net")))
            )

    for v in obj.get("vias", []) or []:
        board.vias.append(
            Via(x=_f(v.get("x")) * k, y=-_f(v.get("y")) * k,
                diameter=max(_f(v.get("diameter"), 24) * k, 0.1),
                hole=max(_f(v.get("hole"), 12) * k, 0.05),
                net=_s(v.get("net")))
        )

    for pair in obj.get("outline", []) or []:
        if isinstance(pair, (list, tuple)) and len(pair) >= 2:
            board.outline.append((_f(pair[0]) * k, -_f(pair[1]) * k))

    nets = [_s(n) for n in (obj.get("nets") or []) if _s(n)]
    for p in board.pads:
        if p.net and p.net not in nets:
            nets.append(p.net)
    for t in board.tracks:
        if t.net and t.net not in nets:
            nets.append(t.net)
    for v in board.vias:
        if v.net and v.net not in nets:
            nets.append(v.net)
    board.nets = nets
    return board


def read_pro_pcb(base: str, window_id: str | None = None) -> PcbBoard:
    """通过 Run API Gateway 读取当前打开的 PCB。"""
    result = execute_eda(base, PRO_READ_JS, window_id=window_id)
    return parse_pro_payload(result)


# --------------------------------------------------------------------------- #
# EasyEDA 标准版 JSON 解析 + 本地接收服务
# --------------------------------------------------------------------------- #

def _parts(line: str) -> list[str]:
    return line.split("~")


def _para_dict(c_para: str) -> dict[str, str]:
    items = c_para.split("`")
    return {items[i]: items[i + 1] for i in range(0, len(items) - 1, 2)}


def _parse_std_pad(line: str, k: float, designator: str = "") -> Pad | None:
    p = _parts(line)
    if len(p) < 10:
        return None
    return Pad(
        number=_s(p[8]),
        x=_f(p[2]) * k,
        y=_f(p[3]) * k,
        width=_f(p[4]) * k,
        height=_f(p[5]) * k,
        rotation=_f(p[11]) if len(p) > 11 else 0.0,
        net=_s(p[7]),
        shape=_s(p[1], "RECT"),
        component=designator,
        layer=_s(p[6], "11"),
    )


def _nearest_component(components: list[Component], x: float, y: float, max_dist: float = 6.0) -> Component | None:
    best = None
    best_d = max_dist * max_dist
    for c in components:
        d = (c.x - x) ** 2 + (c.y - y) ** 2
        if d < best_d:
            best_d = d
            best = c
    return best


def parse_standard_json(data: Any) -> PcbBoard:
    """解析 EasyEDA 标准版 api('getSource', {type:'json'}) 的输出。"""
    if isinstance(data, str):
        data = json.loads(data)
    if not isinstance(data, dict):
        raise EasyEDAError("JSON 根节点必须是对象")
    shapes = data.get("shape")
    if not isinstance(shapes, list):
        raise EasyEDAError("未找到 EasyEDA 标准版 PCB 的 shape 字段")

    board = PcbBoard(
        project=_s(data.get("projectName"), "嘉立创EDA"),
        name=_s(data.get("fileName"), "当前 PCB"),
        source="嘉立创EDA",
    )
    k = PX_TO_MM

    for raw in shapes:
        if not isinstance(raw, str) or not raw:
            continue
        cmd = raw.split("~", 1)[0]
        if cmd == "LIB" and "#@$" in raw:
            header, *body = raw.split("#@$")
            p = _parts(header)
            if len(p) < 7:
                continue
            para = _para_dict(p[3])
            comp = Component(
                id=_s(p[6]),
                designator="?",
                name=_s(para.get("name") or para.get("nameAlias")),
                footprint=_s(para.get("package")),
                x=_f(p[1]) * k,
                y=_f(p[2]) * k,
                rotation=_f(p[4]),
                layer=_s(p[7] if len(p) > 7 else "1"),
            )
            for item in body:
                if item.startswith("TEXT~P~"):
                    tp = _parts(item)
                    if len(tp) > 10 and tp[10]:
                        comp.designator = tp[10]
                elif item.startswith("TEXT~N~"):
                    tp = _parts(item)
                    if len(tp) > 10 and tp[10]:
                        comp.name = tp[10]
                elif item.startswith("PAD~"):
                    pad = _parse_std_pad(item, k, comp.designator)
                    if pad:
                        comp.pads.append(pad)
                        board.pads.append(pad)
                elif item.startswith("TRACK~"):
                    tp = _parts(item)
                    if len(tp) > 4:
                        nums = [ _f(v) * k for v in tp[4].replace(",", " ").split() ]
                        pts = [(nums[i], nums[i + 1]) for i in range(0, len(nums) - 1, 2)]
                        comp.silk.append(pts)
            update_component_bbox(comp)
            board.components.append(comp)
        elif cmd == "PAD":
            pad = _parse_std_pad(raw, k)
            if pad:
                owner = _nearest_component(board.components, pad.x, pad.y)
                if owner:
                    pad.component = owner.designator
                    owner.pads.append(pad)
                    update_component_bbox(owner)
                board.pads.append(pad)
        elif cmd == "TRACK":
            p = _parts(raw)
            if len(p) > 4:
                nums = [_f(v) * k for v in p[4].replace(",", " ").split()]
                pts = [(nums[i], nums[i + 1]) for i in range(0, len(nums) - 1, 2)]
                if len(pts) >= 2:
                    board.tracks.append(
                        Track(points=pts, width=max(_f(p[1]) * k, 0.05),
                              layer=_s(p[2], "1"), net=_s(p[3]))
                    )
        elif cmd == "VIA":
            p = _parts(raw)
            if len(p) > 5:
                board.vias.append(
                    Via(x=_f(p[1]) * k, y=_f(p[2]) * k,
                        diameter=max(_f(p[3]) * k, 0.1),
                        hole=max(_f(p[5]) * k, 0.05),
                        net=_s(p[4]))
                )

    nets = []
    for p in board.pads:
        if p.net and p.net not in nets:
            nets.append(p.net)
    for t in board.tracks:
        if t.net and t.net not in nets:
            nets.append(t.net)
    for v in board.vias:
        if v.net and v.net not in nets:
            nets.append(v.net)
    board.nets = nets
    return board


def parse_any_json(data: Any) -> PcbBoard:
    """自动识别 Pro / 标准版 JSON。"""
    if isinstance(data, dict) and "format" in data and "easyeda-pro" in str(data.get("format")):
        return parse_pro_payload(data)
    if isinstance(data, dict) and isinstance(data.get("shape"), list):
        return parse_standard_json(data)
    raise EasyEDAError("无法识别的 JSON 格式，请导入 EasyEDA Pro 网关数据或标准版 PCB JSON")


STANDARD_PUSH_JS = """var src = api('getSource', {{type: 'json'}});
fetch('http://127.0.0.1:{port}/pcb', {{
  method: 'POST',
  headers: {{'Content-Type': 'application/json'}},
  body: JSON.stringify(src)
}}).then(function(r) {{ return r.text(); }}).then(console.log);"""


class StandardReceiver:
    """在本地监听标准版 EasyEDA 脚本推送的 PCB JSON。"""

    def __init__(self, port: int, on_board: Callable[[PcbBoard], None]):
        self.port = port
        self.on_board = on_board
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        if self._server:
            return
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def _cors(self):
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")

            def do_OPTIONS(self):
                self.send_response(204)
                self._cors()
                self.end_headers()

            def do_GET(self):
                self.send_response(200)
                self._cors()
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"service": "easyeda-std-receiver", "ok": True}).encode())

            def do_POST(self):
                if self.path.split("?")[0] != "/pcb":
                    self.send_response(404)
                    self._cors()
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length).decode("utf-8", errors="replace")
                try:
                    board = parse_standard_json(json.loads(body))
                    owner.on_board(board)
                    self.send_response(200)
                    self._cors()
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"ok": True, "components": len(board.components)}).encode())
                except Exception as exc:
                    self.send_response(400)
                    self._cors()
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"ok": False, "error": str(exc)}).encode())

            def log_message(self, fmt, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
            self._thread = None


# --------------------------------------------------------------------------- #
# 嘉立创EDA 专业版本地项目备份（.epru 源码解析）
# --------------------------------------------------------------------------- #

LCEDA_BACKUP_FOLDER = "online-projects-backup"
EPRU_UNIT_MM = 0.0254  # 文件内坐标单位为 mil


def _documents_dir() -> "Path":
    from pathlib import Path

    try:
        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        )
        try:
            value, _ = winreg.QueryValueEx(key, "Personal")
        finally:
            winreg.CloseKey(key)
        return Path(os.path.expandvars(value))
    except OSError:
        return Path(os.path.expanduser("~")) / "Documents"


def find_lceda_data_dir() -> "Path | None":
    """定位嘉立创EDA 专业版本地数据目录（含 config.json / 备份目录）。"""
    from pathlib import Path

    docs = _documents_dir()
    for name in ("LCEDA-Pro", "EasyEDA-Pro"):
        base = docs / name
        if (base / "config.json").is_file() or (base / LCEDA_BACKUP_FOLDER).is_dir():
            return base
    return None


def _backup_root() -> "Path | None":
    from pathlib import Path

    base = find_lceda_data_dir()
    if base is None:
        return None
    config_path = base / "config.json"
    if config_path.is_file():
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                config = json.load(f)
            custom = config.get("ONLINE_BACKUP_DIR")
            if custom and os.path.isdir(custom):
                return Path(custom)
        except (OSError, json.JSONDecodeError):
            pass
    root = base / LCEDA_BACKUP_FOLDER
    return root if root.is_dir() else None


def list_backup_projects() -> list[dict]:
    """列出本地项目备份，按最新备份时间倒序。"""
    root = _backup_root()
    if root is None:
        return []
    result: list[dict] = []
    for name in os.listdir(root):
        folder = root / name
        if not folder.is_dir():
            continue
        zips = [f for f in folder.iterdir() if f.is_file() and f.suffix.lower() == ".zip"]
        if not zips:
            continue
        latest = max(zips, key=lambda p: p.stat().st_mtime)
        mtime = latest.stat().st_mtime
        result.append({
            "project": name,
            "latest": str(latest),
            "mtime": mtime,
            "time": datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S"),
            "count": len(zips),
        })
    result.sort(key=lambda x: x["mtime"], reverse=True)
    return result


def _split_epru(text: str):
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("||")
        try:
            head = json.loads(parts[0])
        except json.JSONDecodeError:
            continue
        body = None
        if len(parts) > 1:
            raw_body = "||".join(parts[1:]).strip().strip("|").strip()
            if raw_body:
                try:
                    body = json.loads(raw_body)
                except json.JSONDecodeError:
                    body = raw_body
        yield head, body


def _parse_id(value: Any) -> Any:
    if isinstance(value, str) and value.startswith("["):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def _sample_arc(x0: float, y0: float, x1: float, y1: float, sweep_deg: float, steps: int = 8):
    """根据起点、终点、扫描角采样圆弧（文件中的 ARC 段）。"""
    ex, ey = x1 - x0, y1 - y0
    chord = math.hypot(ex, ey)
    if chord < 1e-9 or abs(sweep_deg) < 1e-6:
        return [(x1, y1)]
    sweep = math.radians(sweep_deg)
    half = sweep / 2.0
    tan_half = math.tan(half)
    if abs(tan_half) < 1e-9:
        return [(x1, y1)]
    mx, my = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    nx, ny = -ey / chord, ex / chord
    dist = (chord / 2.0) / tan_half
    cx, cy = mx + nx * dist, my + ny * dist
    r = math.hypot(x0 - cx, y0 - cy)
    a0 = math.atan2(y0 - cy, x0 - cx)
    pts = []
    for i in range(1, steps + 1):
        a = a0 + sweep * i / steps
        pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


def _path_to_polyline(path: list) -> list[tuple[float, float]]:
    """解析 POLY/FILL 的 path 数组（支持 L 折线与 ARC 圆弧）。"""
    pts: list[tuple[float, float]] = []
    if not isinstance(path, list) or len(path) < 2:
        return pts
    x, y = float(path[0]), float(path[1])
    pts.append((x, y))
    i = 2
    n = len(path)
    while i < n:
        tok = path[i]
        if isinstance(tok, str):
            cmd = tok.upper()
            i += 1
            if cmd == "ARC":
                if i + 2 < n:
                    sweep = float(path[i])
                    ex, ey = float(path[i + 1]), float(path[i + 2])
                    pts.extend(_sample_arc(x, y, ex, ey, sweep))
                    x, y = ex, ey
                    i += 3
            elif cmd == "L":
                while i + 1 < n and not isinstance(path[i], str):
                    x, y = float(path[i]), float(path[i + 1])
                    pts.append((x, y))
                    i += 2
            else:
                while i < n and not isinstance(path[i], str):
                    i += 1
        else:
            if i + 1 < n:
                x, y = float(path[i]), float(path[i + 1])
                pts.append((x, y))
                i += 2
            else:
                break
    return pts


def _paths_to_polylines(path: list) -> list[list[tuple[float, float]]]:
    """将 path 字段转换为若干条折线，兼容折线、多段子路径和 CIRCLE 格式。"""
    if not isinstance(path, list) or not path:
        return []
    if isinstance(path[0], list):
        result: list[list[tuple[float, float]]] = []
        for sub in path:
            result.extend(_paths_to_polylines(sub))
        return result
    if isinstance(path[0], str):
        if path[0].upper() == "CIRCLE" and len(path) >= 4:
            cx, cy, r = float(path[1]), float(path[2]), float(path[3])
            pts = [
                (cx + r * math.cos(2 * math.pi * i / 16), cy + r * math.sin(2 * math.pi * i / 16))
                for i in range(17)
            ]
            return [pts]
        return []
    line = _path_to_polyline(path)
    return [line] if len(line) >= 2 else []


def _parse_footprint_doc(records: list) -> dict:
    pads: list[dict] = []
    silk: list[list[tuple[float, float]]] = []
    name = ""
    for head, body in records:
        if not isinstance(body, dict):
            continue
        t = head.get("type")
        if t == "META":
            name = _s(body.get("title"))
        elif t == "PAD":
            default = body.get("defaultPad") or {}
            pads.append({
                "elem": _s(head.get("id")),
                "num": _s(body.get("num")),
                "cx": _f(body.get("centerX")),
                "cy": _f(body.get("centerY")),
                "w": _f(default.get("width")),
                "h": _f(default.get("height")),
                "shape": _s(default.get("padType"), "RECT"),
                "rot": _f(body.get("relativeAngle")) + _f(body.get("padAngle")),
            })
        elif t == "POLY":
            layer = str(body.get("layerId"))
            if layer in ("3", "4"):
                for line in _paths_to_polylines(body.get("path") or []):
                    if len(line) >= 2:
                        silk.append(line)
    return {"name": name, "pads": pads, "silk": silk}


def _transform_pt(px: float, py: float, angle_deg: float, cx: float, cy: float, mirror: bool) -> tuple[float, float]:
    if mirror:
        px = -px
    a = math.radians(angle_deg)
    ca, sa = math.cos(a), math.sin(a)
    return (cx + px * ca - py * sa, cy + px * sa + py * ca)


def parse_epru_source(text: str, project: str = "", pcb_uuid: str | None = None) -> tuple[PcbBoard, dict]:
    """解析嘉立创EDA 专业版 .epru 项目源码，返回 (PcbBoard, 信息)。"""
    docs: list[dict] = []
    cur = None
    for head, body in _split_epru(text):
        if head.get("type") == "DOCHEAD":
            cur = {"head": body if isinstance(body, dict) else {}, "records": []}
            docs.append(cur)
        elif cur is not None:
            cur["records"].append((head, body))

    footprints = {
        d["head"].get("uuid"): _parse_footprint_doc(d["records"])
        for d in docs
        if d["head"].get("docType") == "FOOTPRINT" and d["head"].get("uuid")
    }
    pcb_docs = [d for d in docs if d["head"].get("docType") == "PCB" and len(d["records"]) > 1]
    if not pcb_docs:
        raise EasyEDAError("项目文件中未找到包含数据的 PCB 文档")
    pcb_choices = []
    for d in pcb_docs:
        meta = next((b for h, b in d["records"] if h.get("type") == "META" and isinstance(b, dict)), {})
        pcb_choices.append({"uuid": d["head"].get("uuid"), "title": _s(meta.get("title")) or _s(d["head"].get("uuid")), "records": len(d["records"])})
    if pcb_uuid:
        chosen = next((d for d in pcb_docs if d["head"].get("uuid") == pcb_uuid), None)
        if chosen is None:
            raise EasyEDAError(f"未找到 PCB 文档：{pcb_uuid}")
    else:
        chosen = max(pcb_docs, key=lambda d: len(d["records"]))

    records = chosen["records"]
    meta = next((b for h, b in records if h.get("type") == "META" and isinstance(b, dict)), {})
    pcb_title = _s(meta.get("title")) or "PCB"
    board = PcbBoard(
        project=project or "嘉立创EDA 项目",
        name=pcb_title,
        uuid=_s(chosen["head"].get("uuid")),
        source="本地项目备份",
    )

    k = EPRU_UNIT_MM

    def to_mm(x_mil: float, y_mil: float) -> tuple[float, float]:
        return (x_mil * k, -y_mil * k)

    # 焊盘网络表
    pad_nets: dict[tuple[str, str], str] = {}
    net_names: list[str] = []
    for head, body in records:
        t = head.get("type")
        if t == "PAD_NET":
            rid = _parse_id(head.get("id"))
            if isinstance(rid, list) and len(rid) >= 3:
                net = _s(body.get("padNet")) if isinstance(body, dict) else ""
                if net:
                    pad_nets[(str(rid[1]), str(rid[2]))] = net
        elif t == "NET":
            rid = _parse_id(head.get("id"))
            if isinstance(rid, list) and len(rid) >= 2 and _s(rid[1]):
                net_names.append(_s(rid[1]))

    # 元件属性
    attrs: dict[str, dict[str, str]] = {}
    for head, body in records:
        if head.get("type") == "ATTR" and isinstance(body, dict):
            pid = _s(body.get("parentId"))
            if pid:
                attrs.setdefault(pid, {})[_s(body.get("key"))] = _s(body.get("value"))

    # 元件与焊盘
    for head, body in records:
        if head.get("type") != "COMPONENT" or not isinstance(body, dict):
            continue
        cid = _s(head.get("id"))
        designator = attrs.get(cid, {}).get("Designator") or "?"
        fp_uuid = attrs.get(cid, {}).get("Footprint") or ""
        device_name = ""
        raw_dev = (body.get("attrs") or {}).get("DeviceName")
        if raw_dev:
            try:
                device_name = _s(json.loads(raw_dev).get("name"))
            except (json.JSONDecodeError, AttributeError, TypeError):
                device_name = ""
        fp = footprints.get(fp_uuid) or {"name": "", "pads": [], "silk": []}
        angle = _f(body.get("angle"))
        cx, cy = _f(body.get("x")), _f(body.get("y"))
        mirror = str(body.get("layerId")) == "2"
        comp = Component(
            id=cid,
            designator=designator,
            name=device_name,
            footprint=fp["name"] or fp_uuid,
            x=cx * k,
            y=-cy * k,
            rotation=-angle,
            layer=body.get("layerId", 1),
        )
        for pad_src in fp["pads"]:
            px, py = _transform_pt(pad_src["cx"], pad_src["cy"], angle, cx, cy, mirror)
            x_mm, y_mm = to_mm(px, py)
            net = pad_nets.get((cid, str(pad_src["num"])), "")
            # 封装内 width/height 已是最终 X/Y 尺寸（相对 rotation 不改变取值），rotation 置 0 避免二次交换
            pad = Pad(
                number=str(pad_src["num"]),
                x=x_mm,
                y=y_mm,
                width=pad_src["w"] * k,
                height=pad_src["h"] * k,
                rotation=0,
                net=net,
                shape=_s(pad_src["shape"], "RECT").upper(),
                component=designator,
                layer=body.get("layerId", 1),
            )
            comp.pads.append(pad)
            board.pads.append(pad)
        for line in fp["silk"]:
            pts = []
            for x, y in line:
                tx, ty = _transform_pt(x, y, angle, cx, cy, mirror)
                pts.append(to_mm(tx, ty))
            if len(pts) >= 2:
                comp.silk.append(pts)
        update_component_bbox(comp)
        board.components.append(comp)

    # 走线 / 过孔 / 板框
    for head, body in records:
        if not isinstance(body, dict):
            continue
        t = head.get("type")
        if t == "LINE":
            x1, y1 = to_mm(_f(body.get("startX")), _f(body.get("startY")))
            x2, y2 = to_mm(_f(body.get("endX")), _f(body.get("endY")))
            board.tracks.append(Track(
                points=[(x1, y1), (x2, y2)],
                width=max(_f(body.get("width"), 10) * k, 0.05),
                layer=body.get("layerId", 1),
                net=_s(body.get("netName")),
            ))
        elif t == "VIA":
            x, y = to_mm(_f(body.get("centerX")), _f(body.get("centerY")))
            board.vias.append(Via(
                x=x, y=y,
                diameter=max(_f(body.get("viaDiameter"), 24) * k, 0.1),
                hole=max(_f(body.get("holeDiameter"), 12) * k, 0.05),
                net=_s(body.get("netName")),
            ))
        elif t == "POLY" and str(body.get("layerId")) == "11":
            lines = _paths_to_polylines(body.get("path") or [])
            if lines and len(lines[0]) >= 3:
                board.outline = [to_mm(x, y) for x, y in lines[0]]

    # 网络汇总
    nets: list[str] = []
    for n in net_names:
        if n not in nets:
            nets.append(n)
    for p in board.pads:
        if p.net and p.net not in nets:
            nets.append(p.net)
    for tr in board.tracks:
        if tr.net and tr.net not in nets:
            nets.append(tr.net)
    for v in board.vias:
        if v.net and v.net not in nets:
            nets.append(v.net)
    board.nets = nets
    info = {"pcb_uuid": chosen["head"].get("uuid"), "pcbs": pcb_choices}
    return board, info


def read_project_backup(zip_path: str, project: str = "", pcb_uuid: str | None = None) -> tuple[PcbBoard, dict]:
    """读取 online-projects-backup 中的项目备份 zip。"""
    import zipfile

    with zipfile.ZipFile(zip_path) as z:
        epru_names = [n for n in z.namelist() if n.lower().endswith(".epru")]
        if not epru_names:
            raise EasyEDAError("备份压缩包中没有 .epru 项目文件")
        text = z.read(epru_names[0]).decode("utf-8", errors="replace")
    return parse_epru_source(text, project=project, pcb_uuid=pcb_uuid)


def read_latest_project_backup(project: str | None = None) -> tuple[PcbBoard, dict]:
    """读取最新备份的项目（默认最近修改的项目，即当前打开的项目）。"""
    projects = list_backup_projects()
    if not projects:
        raise EasyEDAError(
            "未找到嘉立创EDA 本地项目备份，请确认文档目录下存在 LCEDA-Pro/online-projects-backup"
        )
    entry = next((p for p in projects if p["project"] == project), None) if project else projects[0]
    if entry is None:
        raise EasyEDAError(f"未找到项目备份：{project}")
    board, info = read_project_backup(entry["latest"], project=entry["project"])
    info.update({"backup_time": entry["time"], "zip": entry["latest"]})
    board.source = f"本地项目备份 {entry['time']}"
    return board, info


# --------------------------------------------------------------------------- #
# 演示数据（未连接 EasyEDA 时可直接查看效果）
# --------------------------------------------------------------------------- #

def make_demo_board() -> PcbBoard:
    """生成一块带元件、焊盘、走线和网络的演示 PCB。"""
    board = PcbBoard(project="Demo_Audio_MCU", name="PCB_主板的演示布局", source="演示数据")
    board.outline = [(0, 0), (100, 0), (100, 65), (0, 65), (0, 0)]

    def add_comp(designator, name, footprint, x, y, pads_spec, rotation=0.0):
        comp = Component(
            id=designator, designator=designator, name=name, footprint=footprint,
            x=x, y=y, rotation=rotation, layer=1,
        )
        for num, dx, dy, w, h, net in pads_spec:
            pad = Pad(number=num, x=x + dx, y=y + dy, width=w, height=h,
                      rotation=rotation, net=net, shape="RECT", component=designator)
            comp.pads.append(pad)
            board.pads.append(pad)
        update_component_bbox(comp)
        board.components.append(comp)
        return comp

    add_comp("U1", "STM32F103C8T6", "LQFP-48_7x7mm", 50, 32,
             [(str(i), -4.5 + (i - 1) * 2.0, -4.5, 0.9, 1.6, "NET_SWD") for i in range(1, 5)] +
             [(str(4 + i), 4.5, -4.5 + (i - 1) * 2.0, 1.6, 0.9, "VCC_3V3") for i in range(1, 5)] +
             [(str(8 + i), 4.5 - (i - 1) * 2.0, 4.5, 0.9, 1.6, "GND") for i in range(1, 5)] +
             [(str(12 + i), -4.5, 4.5 - (i - 1) * 2.0, 1.6, 0.9, "NET_UART") for i in range(1, 5)])
    add_comp("U2", "AMS1117-3.3", "SOT-223", 18, 20,
             [("1", -2.5, 1.5, 1.2, 1.8, "VCC_5V"),
              ("2", 0, 1.5, 1.8, 1.8, "GND"),
              ("3", 2.5, 1.5, 1.2, 1.8, "VCC_3V3")])
    add_comp("C1", "100nF", "0603", 30, 14,
             [("1", -1.0, 0, 0.9, 0.9, "VCC_3V3"), ("2", 1.0, 0, 0.9, 0.9, "GND")], 90)
    add_comp("C2", "10uF", "0805", 34, 20,
             [("1", -1.25, 0, 1.1, 1.2, "VCC_3V3"), ("2", 1.25, 0, 1.1, 1.2, "GND")])
    add_comp("R1", "10k", "0603", 65, 16,
             [("1", -1.0, 0, 0.9, 0.9, "VCC_3V3"), ("2", 1.0, 0, 0.9, 0.9, "NRST")])
    add_comp("R2", "4.7k", "0603", 72, 22,
             [("1", -1.0, 0, 0.9, 0.9, "VCC_3V3"), ("2", 1.0, 0, 0.9, 0.9, "SWDIO")])
    add_comp("Y1", "8MHz", "HC49-SMD", 62, 45,
             [("1", -2.5, 0, 1.6, 1.6, "OSC_IN"), ("2", 2.5, 0, 1.6, 1.6, "OSC_OUT")])
    add_comp("C3", "22pF", "0603", 57, 52,
             [("1", -1.0, 0, 0.9, 0.9, "OSC_IN"), ("2", 1.0, 0, 0.9, 0.9, "GND")])
    add_comp("C4", "22pF", "0603", 68, 52,
             [("1", -1.0, 0, 0.9, 0.9, "OSC_OUT"), ("2", 1.0, 0, 0.9, 0.9, "GND")])
    add_comp("J1", "SWD", "Header_1x4", 88, 26,
             [(str(i), 0, -4.5 + (i - 1) * 3.0, 1.7, 1.7, n)
              for i, n in enumerate(["VCC_3V3", "SWDIO", "SWCLK", "GND"], 1)])
    add_comp("J2", "USB", "Type-C-16P", 8, 42,
             [("A4", 3.0, -3.0, 1.0, 1.5, "VCC_5V"),
              ("A1", 3.0, 3.0, 1.0, 1.5, "GND"),
              ("D+", 3.0, -1.0, 1.0, 1.5, "USB_D+"),
              ("D-", 3.0, 1.0, 1.0, 1.5, "USB_D-")])

    # 已布通的部分走线
    routes = [
        ("VCC_3V3", [(20.5, 21.5), (24, 21.5), (24, 14), (29, 14)]),
        ("VCC_3V3", [(35.25, 20), (41, 20), (41, 27.5), (45.5, 27.5)]),
        ("VCC_3V3", [(54.5, 27.5), (61, 27.5), (61, 16), (64, 16)]),
        ("GND", [(35.25, 20), (38, 20), (38, 55), (69, 55)]),
        ("SWDIO", [(73, 22), (78, 22), (78, 29), (88, 29)]),
        ("NRST", [(66, 16), (75, 16), (75, 10), (80, 10)]),
        ("OSC_IN", [(59.5, 45), (57, 45), (57, 52)]),
        ("OSC_OUT", [(64.5, 45), (68, 45), (68, 52)]),
    ]
    for net, pts in routes:
        board.tracks.append(Track(points=pts, width=0.3, layer=1, net=net))

    board.vias = [
        Via(x=38, y=55, diameter=0.7, hole=0.35, net="GND"),
        Via(x=41, y=27.5, diameter=0.7, hole=0.35, net="VCC_3V3"),
        Via(x=78, y=22, diameter=0.7, hole=0.35, net="SWDIO"),
    ]
    board.nets = sorted({p.net for p in board.pads if p.net} | {t.net for t in board.tracks if t.net})
    return board
