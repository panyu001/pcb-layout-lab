# flet-easyeda — 嘉立创EDA PCB 布局查看器

基于 Flet 的 PCB 布局可视化工具：通过嘉立创EDA 专业版自带 CLI 读取当前项目信息与 PCB，可在「显示内容」中选择查看 **PCB 图** 或 **电原理图**。PCB 图显示元件封装、焊盘、走线、过孔和网络飞线；电原理图显示图页渲染结果，并按功能分区框与连线关系把相关元器件分组，方便后期布局时把有连线的元器件放在一起。

## 安装与运行

```bash
pip install -r requirements.txt
python main.py
```

## 连接嘉立创EDA 专业版（原生 CLI，默认模式）

嘉立创EDA 专业版客户端（≥ 4.1.70）自带命令行 `easyeda-pro` / `lceda-pro`，本应用已内置其调用方式，
不需要安装任何扩展或启动额外服务。

应用启动时默认使用 **嘉立创EDA 专业版（原生 CLI）**：

1. 「CLI 路径」留空即自动探测（`C:\Program Files\lceda-pro\lceda-pro.exe`、客户端内置 `resources/app/cli-node.js`）；
2. 点「连接 CLI」→ 自动执行 `doctor` 与 `session list`，并把会话填入「编辑器会话」下拉框，同时读取当前 PCB 并更新元器件列表；
3. 选好会话后点「读取当前 PCB」→ 通过 `invoke` 在编辑器内执行只读脚本，返回元件坐标/旋转/焊盘尺寸、走线、过孔与网络。

## 当前项目（本地备份，免连接）

嘉立创EDA 专业版会把在线项目的备份 zip 存在 `文档\LCEDA-Pro\online-projects-backup\<项目名>\<项目名>_<时间>.zip`，
其中 `<项目名>.epru` 是纯文本项目源码（mil 坐标、Y 向上）。

在「数据来源」选择 **当前项目（本地备份，免连接）** 时，应用会读取**最近修改的项目备份**并解析 PCB：

- 元件：`COMPONENT` + `ATTR`（Designator/Footprint）+ `FOOTPRINT` 文档中的 `PAD` 几何；
- 网络：`PAD_NET` / `NET` / 走线 `netName`；
- 走线 `LINE`、过孔 `VIA`、板框 `POLY(layerId=11)`（含 ARC 圆角）。

左上角「本地备份项目」可在多个项目间切换；点「读取最新备份」可重新读取。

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

## 原理图查看与元器件分组

连接 CLI 后，「连接并显示」面板会读取当前项目名称、PCB、原理图与图页信息：

- 「显示内容」选择 **电原理图**，右侧通过 `sch_Document.renderRegion` 渲染当前图页 PNG；
- 「原理图图页」可切换 `P1 / P4 / P7 / P2 / P3 / P8` 等图页；
- 右侧「元件 / 网络 / 分组」切到 **分组** 标签，可查看按原理图功能分区框（紫色虚线框及标题）归类的元器件，以及分区内的主要信号网络；未落在分区框内的元器件会按网络连接强度自动归入最相关的分组。

也可以直接运行独立的 Python 程序，在终端输出分组或导出 JSON / Markdown：

```bash
python schematic_grouping.py
python schematic_grouping.py --json groups.json --md groups.md
python schematic_grouping.py --schematic Schematic2_1
```

## 中间件数据导出与布局算法实验

除了查看界面，项目现在提供面向 Python/AI 算法的中间件层：

```bash
# 1. 导出统一项目数据集（PCB + 原理图分组 + 默认约束 + BOM/网络表）
python middleware.py --out project_data.json --pcb PCB2_1 --bom-csv bom.csv --netlist-csv nets.csv

# 2. 在数据集上运行布局算法并校验、评估
python layout_lab.py --input project_data.json --algorithm force_directed --out proposal.json --report metrics.json

# 2b. 自定义综合代价权重（可只写要覆盖的项）
python layout_lab.py --input project_data.json --algorithm force_directed --weights '{"crossing": 30, "move_distance": 0.2}'

# 2c. 多算法对比并按综合代价排序
python layout_lab.py --input project_data.json --compare --algorithms noop,greedy_swap,force_directed --out-dir ./compare_out --report comparison.json

# 3. 也可以直接从嘉立创EDA 实时导出并实验
python layout_lab.py --pcb PCB2_1 --algorithm noop --out proposal.json --report metrics.json

# 查看内置算法
python layout_lab.py --list-algorithms
```

- 数据格式 `jlc-eda-middleware-v1` 包含：PCB 元件/焊盘/网络/板框/走线、原理图图页与分组、分组到 PCB 的簇映射（`pcb_groups`）、默认约束（自动锁定连接器/接插件）。
- 内置算法：`noop`（零基线）、`jitter`（随机扰动，用于测试校验器）、`greedy_swap`（按 HPWL 交换未锁定器件并保持无重叠/板内）、`force_directed`（信号网络引力 + 原位置回拉 + 同层软间距斥力 + 重叠斥力 + 合法化分离；默认按线长/交叉平衡调参）。
- 外部算法插件约定：`python your_algo.py --input project_data.json --output proposal.json`，输出 `moves` 列表即可，由 `layout_lab.py` 负责校验与指标对比。
- 校验器会检查锁定件移动、板框/边距、keepout、左右/区域约束、同层重叠与相对位置；指标包含 HPWL、MST 线长、飞线交叉、重叠面积、移动距离、约束违反与综合代价。
- 可用 `--constraints constraints.json` 覆盖数据集里的约束（锁定件、左右/区域、keepout、相对位置）；默认会自动锁定连接器/接插件。
- 「约束与提案」面板的「加载约束」「保存约束」按钮可加载/导出当前 PCB 的约束 JSON；加载后会立即重新校验已打开的提案预览，并用于项目数据导出。
- 综合代价默认权重为 `hpwl=1, wirelength=1, crossing=20, overlap=10, issue=50, move_distance=0`，可通过 `--weights` 覆盖。
- 「约束与提案」面板的「导出项目数据」按钮，可直接保存当前 PCB 的统一数据包；「预览提案」按钮可加载 `proposal.json`，在 PCB 画布上叠加目标位置（绿框/冲突红框）、移动箭头与原位置灰框，「清除预览」恢复原始显示。

## 版本历史、正反面显示与评分

### 存储系统
- `storage.py` 使用 SQLite 索引 + JSON 快照保存每个版本（PCB、提案、约束、指标、评分、预览图）：
```bash
python storage.py list
python storage.py show 1
python storage.py diff 1 2
```
- 默认历史目录为 `~/.jlc-eda-layout/history`，可用环境变量 `JLC_EDA_HISTORY_DIR` 覆盖。
- 「版本与评分」面板可填写备注并「保存当前版本」；版本列表支持「加载」回放与「对比上一版」查看移动器件数、评分/HPWL/交叉变化。

### 正反面显示
- 「显示与图层」面板新增「显示面」：全部层 / 正面（顶层） / 反面（底层），以及「反面镜像(翻板)」开关；默认显示底层不镜像。
- 渲染器按层语义过滤元件、焊盘、走线；通孔/多层焊盘（11/12）在正反面均显示，并兼容 1/2 与 82/85 等层 ID。

### 模拟走线与拥塞热力图
- `routing_preview.py` 基于布局/提案后的焊盘位置，为每个信号网络的 MST 边生成快速 45° 模拟走线，估算顶层/底层、过孔数量、模拟总长与 4mm 网格拥塞。
- 「显示与图层」面板新增「模拟走线」「拥塞热力图」开关；模拟走线仅用于预览，不写回嘉立创EDA，支持按正反面过滤。
- 「版本与评分」面板显示模拟走线完成率、过孔数与拥塞值；`layout_lab.py --simulate-routing` 与 `scoring.py --simulate-routing` 会用模拟走线结果计算可布线性评分。

### 打分系统
- `scoring.py` 将指标与校验结果归一化为 0-100 分，包含 6 个维度：合法性、可布线性、线长、交叉/过孔、约束满足度、可制造性，并输出等级与问题统计：
```bash
python scoring.py --input project_data.json --proposal proposal.json --out score.json
```
- `layout_lab.py` 的报告会自动附带原始/提案评分对比；界面实时显示当前布局评分。

## 其他数据来源

- **导入 PCB JSON 文件**：支持导入嘉立创EDA 专业版读取结果 JSON；
- **演示数据**：无需连接嘉立创EDA 即可查看元件与网络绘制效果。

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

界面采用多面板工作区：顶部状态栏、左侧功能列表、中间视口、右侧属性/参数面板、底部时间线日志（可折叠）。左侧「功能」列表切换右侧属性面板，默认进入第一个功能 **连接并显示**：

- **连接并显示**：数据来源、连接/读取、CLI 会话、显示内容（PCB 图 / 电原理图）、PCB 文档、原理图图页、项目信息；
- **显示与图层**：元件封装、焊盘、走线、飞线、位号、网络名、网格、模拟走线、拥塞热力图、自动刷新，以及显示面、反面镜像、高亮网络与缩放；
- **元件 / 网络 / 分组**：搜索与列表切换；
- **约束与提案**：导出项目数据、预览/清除提案、加载/保存约束与约束摘要；
- **版本与评分**：实时评分、保存当前版本、历史版本列表与对比。

- 板框固定不再拖动平移，窗口缩放/最大化时自动适应画布并保留四周留白；滚轮缩放、点击元件或焊盘高亮（元件显示位置与尺寸，焊盘高亮所属网络），鼠标悬停显示板坐标；
- 可直接在 PCB 画布上拖动元器件移动位置（仅本地预览，不写回嘉立创EDA）；拖动采用“静态底图缓存 + 元件精灵层 + 16ms 事件节流”，拖动中只移动被拖元件小图，不重绘整板；松开后重新计算评分与模拟走线，并可用于保存历史版本；
- 右侧「元件 / 网络 / 分组」可搜索/筛选位号或封装，切换显示元件封装、焊盘、走线、网络飞线、位号、网络名与网格，也可按网络高亮；可切换全部层/正面/反面与反面镜像；
- CLI 模式下勾选「自动刷新(3s)」可跟随编辑器中的布局修改持续更新（保留当前缩放与高亮，切换数据来源会自动停止）；
- 选中元件后按 `空格` 可围绕元件外框中心原地旋转 90°（同步旋转焊盘、丝印与元件原点，保持外形不变，仅本地预览）；快捷键：`F` 适应窗口、`+`/`-` 缩放、`Esc` 取消网络高亮；右侧顶部下载按钮可导出当前布局 PNG；
- 勾选「网络名」后左上角显示按焊盘数排序的网络图例；元件列表显示旋转角并高亮选中项；
- 虚线为按网络最小生成树计算的飞线（ratsnest），实线为已布线走线。

## 截图驱动的迭代记录

`_iter/iter_01.png` ~ `iter_10.png` 为实际启动 Flet 窗口后逐步操作并截取的画面，覆盖：网络图例、显示选项同步、图例字形、导出按钮、快捷键、缩放、状态时间戳、标准版模式、元件选中与旋转、最终组合验证。其中修复了「显示选项复选框未同步到渲染选项」的实际缺陷。可用 `_iter_harness.py` 复现截图过程。

## 文件说明

| 文件 | 说明 |
|---|---|
| `main.py` | Flet 主界面与交互 |
| `easyeda_client.py` | 嘉立创EDA 原生 CLI 调用、本地项目备份解析、JSON 解析与演示数据 |
| `pcb_model.py` | 统一 PCB 数据模型（mm、Y 向下）与飞线计算 |
| `pcb_render.py` | Pillow 绘制元件、焊盘、走线、网络与命中测试 |
| `schematic_grouping.py` | 读取原理图图页/网表，按功能分区框与网络连接对元器件分组（可独立运行） |
| `middleware.py` | 统一项目数据包导出/读取、BOM/网络表 CSV、数据校验（可独立运行） |
| `constraints.py` | 布局约束模型：锁定件、左右/区域、keepout、相对位置与默认自动锁定规则 |
| `proposal.py` | 布局提案格式、几何变换与合法性校验器 |
| `metrics.py` | HPWL、MST 线长、飞线交叉、重叠、约束违反等布局指标 |
| `layout_algorithms.py` | 算法插件接口与内置基线算法（noop / jitter / force_directed） |
| `layout_lab.py` | 布局算法实验台 CLI：运行算法、校验提案、输出指标对比报告 |
| `scoring.py` | 布局评分系统：合法性/可布线性/线长/交叉/约束/可制造性 6 维评分与等级 |
| `storage.py` | 版本历史存储：SQLite 索引 + JSON 快照，支持列表、加载、对比与导出 |
| `routing_preview.py` | 快速模拟走线：45° MST 走线、过孔估算、网格拥塞热力图与走线摘要 |
| `roadmap.html` | 交互式迭代路线图（9 个阶段 62 项任务，可勾选与筛选） |

> 元件尺寸由焊盘与丝印几何计算得到包围盒（EasyEDA Pro 扩展 API 未直接提供元件包围盒接口）。
