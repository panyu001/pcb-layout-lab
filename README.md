# flet-easyeda — EasyEDA PCB 布局查看器

基于 Flet 的 PCB 布局可视化工具：连接 EasyEDA 读取当前项目的 PCB，在右侧显示元件封装、焊盘、走线、过孔和网络飞线，并列出每个元件的位置与尺寸（mm）。

## 安装与运行

```bash
pip install -r requirements.txt
python main.py
```

## 当前项目（本地备份，免连接，默认模式）

嘉立创EDA 专业版会把在线项目的备份 zip 存在 `文档\LCEDA-Pro\online-projects-backup\<项目名>\<项目名>_<时间>.zip`，
其中 `<项目名>.epru` 是纯文本项目源码（mil 坐标、Y 向上）。

本应用启动时会自动读取**最近修改的项目备份**并解析 PCB：

- 元件：`COMPONENT` + `ATTR`（Designator/Footprint）+ `FOOTPRINT` 文档中的 `PAD` 几何；
- 网络：`PAD_NET` / `NET` / 走线 `netName`；
- 走线 `LINE`、过孔 `VIA`、板框 `POLY(layerId=11)`（含 ARC 圆角）。

左上角「本地备份项目」可在多个项目间切换；点「读取最新备份」可重新读取。

## 连接 EasyEDA Pro（原生 CLI，无需网关扩展）

嘉立创EDA 专业版客户端（≥ 4.1.70）自带命令行 `easyeda-pro` / `lceda-pro`，本应用已内置其调用方式，
不需要安装 Run API Gateway 扩展，也不需要启动 bridge server。

在应用左上角「数据来源」选择 **EasyEDA Pro（原生 CLI）**：

1. 「CLI 路径」留空即自动探测（`C:\Program Files\lceda-pro\lceda-pro.exe`、客户端内置 `resources/app/cli-node.js`）；
2. 点「连接 CLI」→ 自动执行 `doctor` 与 `session list`，并把会话填入「编辑器会话」下拉框；
3. 选好会话后点「读取当前 PCB」→ 通过 `invoke` 在编辑器内执行只读脚本，返回元件坐标/旋转/焊盘尺寸、走线、过孔与网络。

底层使用的命令（等价于手动执行）：

```bash
easyeda-pro doctor                       # 探测 endpoint 与版本
easyeda-pro session list                 # 列出编辑器会话（sessionId / origin / path / title）
easyeda-pro invoke --session <ID> --code-file read_pcb.js   # 在会话内执行 JS
easyeda-pro open --path "<项目>.eprj3"    # 打开工程（可选）
easyeda-pro mode query                   # 查看 online / offline / half_offline
easyeda-pro session close --session <ID> --destroy          # 用完关闭 CLI 打开的窗口
```

> 说明：客户端的 `easyeda-pro.exe` 是 GUI 子系统程序，PowerShell 捕获其 stdout 不可靠；
> 本应用优先以 Node 模式运行客户端内置的 `resources/app/cli-node.js`（同一套 CLI 内核，stdout 为纯 JSON），
> 找不到时回退到直接调用可执行文件。
>
> CLI 通过本地命名管道 `\\.\pipe\<端点名>` 与编辑器通信（端点名 = 应用名去空格 + sha256(userData 目录)[:8]）。
> 若管道不可访问或客户端未运行，应用会**自动改读本地项目备份**并在状态栏说明。

## 连接 EasyEDA Pro（API 网关，可选）

1. 安装 Node.js 18+，下载 [easyeda-api-skill](https://github.com/easyeda/easyeda-api-skill/releases/latest/download/easyeda-api-skill.zip) 并解压，在解压目录执行 `npm install`；
2. 启动桥接服务：`npm run server`（默认监听 `127.0.0.1:49620~49629`）；
3. 在 EasyEDA Pro 中安装 [Run API Gateway](https://jlcext.com/item/oshwhub-official/run-api-gateway) 扩展，并在扩展管理器中启用「允许外部交互」；点击顶部菜单 `API Gateway → Reconnect`，直到显示 `Bridge connected`；
4. 本应用选择「EasyEDA Pro（API 网关）」，点「连接 EasyEDA」自动扫描端口并读取当前 PCB。

## 连接 EasyEDA 标准版

1. 选择「EasyEDA 标准版（本地推送）」，点「启动本地接收」（默认 `127.0.0.1:18765`）；
2. 点「复制推送脚本」，粘贴到标准版「高级 → 扩展 → 运行脚本代码」中执行；当前 PCB 的 JSON 会自动推送到本窗口并绘制。

## 其他数据来源

- **导入 PCB JSON 文件**：支持标准版 PCB JSON 与 Pro 网关返回的 JSON；
- **演示数据**：无需连接 EasyEDA 即可查看元件与网络绘制效果。

## flet-mcp（API 校验与迭代）

已安装与 Flet 0.86.5 匹配的 `flet-mcp==0.86.5` 与 `flet-cli==0.86.5`：

```bash
pip install -r requirements.txt
flet mcp                                   # stdio，供 Claude Desktop / Cursor / VS Code 等 MCP 客户端使用
flet mcp --transport streamable-http --port 8000
```

MCP 客户端配置示例：

```json
{ "mcpServers": { "flet": { "command": "flet", "args": ["mcp"] } } }
```

可用工具：`list_controls`、`get_api`、`get_enum`、`search_enum_members`、`enum_has_member`、`find_icon`；
也可在脚本中 `from flet_mcp import mcp` 直接以 FastMCP 方式调用，用 `ApiStore` 校验项目代码中的控件与枚举。

## 交互

- 滚轮缩放、拖动平移、点击元件或焊盘高亮（元件显示位置与尺寸，焊盘高亮所属网络），鼠标悬停显示板坐标；
- 左侧可搜索/筛选位号或封装，切换显示元件封装、焊盘、走线、网络飞线、位号、网络名与网格，也可按网络高亮；
- 多个 EasyEDA 窗口连接时可通过「EDA 窗口」下拉框切换；勾选「自动刷新(3s)」可跟随 EDA 中的布局修改持续更新（保留当前缩放与高亮，切到非 Pro 模式会自动停止）；
- 快捷键：`F` 适应窗口、`+`/`-` 缩放、`Esc` 取消网络高亮；右侧顶部下载按钮可导出当前布局 PNG；
- 勾选「网络名」后左上角显示按焊盘数排序的网络图例；元件列表显示旋转角并高亮选中项；
- 虚线为按网络最小生成树计算的飞线（ratsnest），实线为已布线走线。

## 截图驱动的迭代记录

`_iter/iter_01.png` ~ `iter_10.png` 为实际启动 Flet 窗口后逐步操作并截取的画面，覆盖：网络图例、显示选项同步、图例字形、导出按钮、快捷键、缩放、状态时间戳、标准版模式、元件选中与旋转、最终组合验证。其中修复了「显示选项复选框未同步到渲染选项」的实际缺陷。可用 `_iter_harness.py` 复现截图过程。

## 文件说明

| 文件 | 说明 |
|---|---|
| `main.py` | Flet 主界面与交互 |
| `easyeda_client.py` | Pro 网关连接与 JS 读取、标准版解析与本地接收、演示数据 |
| `pcb_model.py` | 统一 PCB 数据模型（mm、Y 向下）与飞线计算 |
| `pcb_render.py` | Pillow 绘制元件、焊盘、走线、网络与命中测试 |

> 元件尺寸由焊盘与丝印几何计算得到包围盒（EasyEDA Pro 扩展 API 未直接提供元件包围盒接口）。
