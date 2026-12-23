# -*- coding: utf-8 -*-
"""嘉立创EDA 原理图读取与元器件分组。

通过嘉立创EDA 专业版原生 CLI 读取当前项目信息、原理图图页、网表与图页元素，
再根据原理图中的功能分区框（矩形 + 标题文本）和网络连接关系，把相关元器件归类到一起，
方便后续 PCB 布局时把有连线的元器件摆放在一起。

既可以作为模块被界面调用，也可以直接运行：

    python schematic_grouping.py
    python schematic_grouping.py --json groups.json --md groups.md
"""

from __future__ import annotations

import argparse
import base64
import json
import re
from dataclasses import dataclass, field
from typing import Any

from easyeda_client import EasyEDACli, EasyEDAError

# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #


@dataclass
class SchematicPage:
    uuid: str
    name: str
    schematic_uuid: str
    schematic_name: str
    width: float = 1200.0
    height: float = 900.0


@dataclass
class PcbInfo:
    uuid: str
    name: str


@dataclass
class ProjectInfo:
    uuid: str = ""
    name: str = ""
    pcbs: list[str] = field(default_factory=list)
    pcb_items: list[PcbInfo] = field(default_factory=list)
    schematics: list[str] = field(default_factory=list)
    pages: list[SchematicPage] = field(default_factory=list)

    def pages_of(self, schematic_name: str) -> list[SchematicPage]:
        return [p for p in self.pages if p.schematic_name == schematic_name]


@dataclass
class SchComponent:
    designator: str
    value: str = ""
    footprint: str = ""
    device: str = ""
    page: str = ""
    schematic: str = ""
    x: float = 0.0
    y: float = 0.0
    nets: list[str] = field(default_factory=list)


@dataclass
class ComponentGroup:
    name: str
    page: str
    schematic: str
    components: list[SchComponent] = field(default_factory=list)
    signal_nets: list[str] = field(default_factory=list)
    reason: str = "原理图功能分区框"


# --------------------------------------------------------------------------- #
# 与编辑器通信的 JS
# --------------------------------------------------------------------------- #

_SCH_META_JS = r"""
const aval = async (fn, d) => { try { return await fn(); } catch (e) { return d; } };
const project = await aval(() => eda.dmt_Project.getCurrentProjectInfo(), {}) || {};
const pcbs = await aval(() => eda.dmt_Pcb.getAllPcbsInfo(), []) || [];
const schs = await aval(() => eda.dmt_Schematic.getAllSchematicsInfo(), []) || [];
const pages = await aval(() => eda.dmt_Schematic.getAllSchematicPagesInfo(), []) || [];
const schName = {};
for (const s of schs) schName[s.uuid] = s.name || '';
return {
  project: { uuid: String(project.uuid || ''), name: String(project.friendlyName || project.name || '') },
  pcbs: (Array.isArray(pcbs) ? pcbs : []).map(p => ({ uuid: String(p.uuid || ''), name: String(p.name || '') })),
  schematics: (Array.isArray(schs) ? schs : []).map(s => ({ uuid: String(s.uuid || ''), name: String(s.name || '') })),
  pages: (Array.isArray(pages) ? pages : []).map(p => {
    const tb = p.titleBlockData || {};
    const w = tb.Width && tb.Width.value !== undefined ? Number(tb.Width.value) : 1200;
    const h = tb.Height && tb.Height.value !== undefined ? Number(tb.Height.value) : 900;
    return {
      uuid: String(p.uuid || ''),
      name: String(p.name || ''),
      schematicUuid: String(p.parentSchematicUuid || ''),
      schematicName: String(schName[p.parentSchematicUuid] || ''),
      width: isFinite(w) && w > 0 ? w : 1200,
      height: isFinite(h) && h > 0 ? h : 900,
    };
  }),
};
"""

_SCH_ANALYZE_JS = r"""
const aval = async (fn, d) => { try { return await fn(); } catch (e) { return d; } };
const project = await aval(() => eda.dmt_Project.getCurrentProjectInfo(), {}) || {};
const pcbs = await aval(() => eda.dmt_Pcb.getAllPcbsInfo(), []) || [];
const schs = await aval(() => eda.dmt_Schematic.getAllSchematicsInfo(), []) || [];
const pages = await aval(() => eda.dmt_Schematic.getAllSchematicPagesInfo(), []) || [];
const schName = {};
for (const s of schs) schName[s.uuid] = s.name || '';

const parseNetlist = (text) => {
  const out = {};
  if (!text) return out;
  try {
    const d = JSON.parse(text);
    const comps = d.components || {};
    for (const key of Object.keys(comps)) {
      const c = comps[key] || {};
      const props = c.props || {};
      const des = String(props['Designator'] || '');
      if (!des) continue;
      const nets = [];
      const pinInfo = c.pinInfoMap || {};
      for (const pk of Object.keys(pinInfo)) {
        const net = pinInfo[pk] && pinInfo[pk].net;
        if (net && nets.indexOf(net) < 0) nets.push(String(net));
      }
      out[des] = {
        designator: des,
        value: String(props['Value'] || props['Manufacturer Part'] || props['DeviceName'] || props['Name'] || ''),
        footprint: String(props['FootprintName'] || props['Footprint'] || ''),
        device: String(props['DeviceName'] || ''),
        nets: nets,
      };
    }
  } catch (e) {
    out.__error = String(e);
  }
  return out;
};

const out = {
  project: { uuid: String(project.uuid || ''), name: String(project.friendlyName || project.name || '') },
  pcbs: (Array.isArray(pcbs) ? pcbs : []).map(p => ({ uuid: String(p.uuid || ''), name: String(p.name || '') })),
  schematics: (Array.isArray(schs) ? schs : []).map(s => ({ uuid: String(s.uuid || ''), name: String(s.name || '') })),
  pages: [],
  netlists: {},
};

// 逐个原理图打开其第一个图页并取网表（网表接口只返回当前原理图的网表）
for (const s of (Array.isArray(schs) ? schs : [])) {
  const first = (Array.isArray(pages) ? pages : []).find(p => p.parentSchematicUuid === s.uuid);
  if (!first) continue;
  const tabId = await aval(() => eda.dmt_EditorControl.openDocument(first.uuid), null);
  if (tabId) await aval(() => eda.dmt_EditorControl.waitForDocumentReady(tabId, 15000), false);
  const text = await aval(() => eda.sch_Netlist.getNetlist('JLCEDA'), '');
  out.netlists[s.uuid] = parseNetlist(typeof text === 'string' ? text : '');
}

// 逐页读取图元与功能分区框
for (const p of (Array.isArray(pages) ? pages : [])) {
  const tb = p.titleBlockData || {};
  const w = tb.Width && tb.Width.value !== undefined ? Number(tb.Width.value) : 1200;
  const h = tb.Height && tb.Height.value !== undefined ? Number(tb.Height.value) : 900;
  const W = isFinite(w) && w > 0 ? w : 1200;
  const H = isFinite(h) && h > 0 ? h : 900;
  const base = {
    projectId: String(project.uuid || ''),
    schematicName: String(schName[p.parentSchematicUuid] || ''),
    pageName: String(p.name || ''),
  };
  const pageItem = {
    uuid: String(p.uuid || ''),
    name: String(p.name || ''),
    schematicUuid: String(p.parentSchematicUuid || ''),
    schematicName: base.schematicName,
    width: W,
    height: H,
    comps: [],
    rects: [],
    wires: [],
    texts: [],
  };
  const r = await aval(() => eda.sch_Document.getElementsInRegion({
    ...base,
    region: { minX: 0, minY: 0, maxX: W, maxY: H },
  }), null);
  const els = (r && r.ok && r.value && (r.value.elements || r.value)) || [];
  for (const e of (Array.isArray(els) ? els : [])) {
    if (!e) continue;
    if (e.type === 'Component') {
      pageItem.comps.push({ designator: String(e.designator || ''), x: Number(e.x || 0), y: Number(e.y || 0) });
    } else if (e.type === 'Rectangle') {
      const g = e.geometry || {};
      pageItem.rects.push({
        x: Number(g.x || 0), y: Number(g.y || 0),
        w: Number(g.width || 0), h: Number(g.height || 0), title: '',
      });
    } else if (e.type === 'Wire') {
      pageItem.wires.push({ net: String(e.net || ''), line: e.line || [] });
    } else if (e.type === 'Text') {
      pageItem.texts.push(String(e.text || ''));
    }
  }
  // 每个分区框的标题位于框顶边附近，按区域查询该条带里的文本
  for (const rc of pageItem.rects) {
    const q = await aval(() => eda.sch_Document.getElementsInRegion({
      ...base,
      region: { minX: rc.x - 5, minY: rc.y - 25, maxX: rc.x + rc.w, maxY: rc.y + 25 },
      types: ['Text'],
    }), null);
    const t = (q && q.ok && q.value && (q.value.elements || q.value)) || [];
    const titles = (Array.isArray(t) ? t : []).map(e => String((e && e.text) || '').trim()).filter(Boolean);
    rc.title = titles.join(' / ');
  }
  out.pages.push(pageItem);
}
return out;
"""


def _render_page_js(schematic_name: str, page_name: str, width: float, height: float, out_width: int) -> str:
    return f"""
const aval = async (fn, d) => {{ try {{ return await fn(); }} catch (e) {{ return {{__err: String(e && e.message || e)}}; }} }};
const project = await aval(() => eda.dmt_Project.getCurrentProjectInfo(), {{}}) || {{}};
const r = await aval(() => eda.sch_Document.renderRegion({{
  projectId: String(project.uuid || ''),
  schematicName: {json.dumps(schematic_name)},
  pageName: {json.dumps(page_name)},
  region: {{ minX: 0, minY: 0, maxX: {float(width)}, maxY: {float(height)} }},
  width: {int(out_width)},
  format: 'png',
}}), null);
if (!r || !r.ok) return {{ ok: false, error: (r && r.error) || r || 'renderRegion failed' }};
const f = r.value;
if (!f || typeof f.arrayBuffer !== 'function') return {{ ok: false, error: 'renderRegion 未返回文件对象' }};
const bytes = new Uint8Array(await f.arrayBuffer());
let bin = '';
const chunk = 0x8000;
for (let i = 0; i < bytes.length; i += chunk) {{
  bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
}}
return {{ ok: true, b64: btoa(bin), size: bytes.length }};
"""


# --------------------------------------------------------------------------- #
# 读取与解析
# --------------------------------------------------------------------------- #


def resolve_session_id(cli: EasyEDACli, session_id: str | None = None) -> str:
    sessions = cli.session_list()
    alive = [s for s in sessions if str(s.get("status", "alive")).lower() in ("alive", "running")]
    target = None
    if session_id:
        target = next((s for s in alive if s.get("sessionId") == session_id), None)
    if target is None:
        target = next((s for s in alive if s.get("origin") == "user"), None) or (alive[0] if alive else None)
    if target is None:
        raise EasyEDAError("没有可用的编辑器会话，请先在嘉立创EDA 专业版中打开工程")
    return str(target["sessionId"])


def _parse_project(raw: dict) -> ProjectInfo:
    proj = raw.get("project") or {}
    info = ProjectInfo(
        uuid=str(proj.get("uuid") or ""),
        name=str(proj.get("name") or "当前项目"),
        pcbs=[str(p.get("name") or "") for p in (raw.get("pcbs") or []) if p.get("name")],
        pcb_items=[
            PcbInfo(uuid=str(p.get("uuid") or ""), name=str(p.get("name") or ""))
            for p in (raw.get("pcbs") or []) if p.get("name")
        ],
        schematics=[str(s.get("name") or "") for s in (raw.get("schematics") or []) if s.get("name")],
    )
    for p in raw.get("pages") or []:
        info.pages.append(
            SchematicPage(
                uuid=str(p.get("uuid") or ""),
                name=str(p.get("name") or ""),
                schematic_uuid=str(p.get("schematicUuid") or ""),
                schematic_name=str(p.get("schematicName") or ""),
                width=float(p.get("width") or 1200),
                height=float(p.get("height") or 900),
            )
        )
    return info


def read_project_info(cli: EasyEDACli, session_id: str | None = None) -> ProjectInfo:
    """读取当前项目名称、PCB、原理图及图页信息（不打开图页，速度快）。"""
    sid = resolve_session_id(cli, session_id)
    raw = cli.invoke(sid, code=_SCH_META_JS, timeout_ms=30000) or {}
    return _parse_project(raw)


def render_schematic_page(
    cli: EasyEDACli,
    page: SchematicPage,
    project_uuid: str,
    session_id: str | None = None,
    out_width: int = 1600,
) -> bytes:
    """渲染指定原理图图页为 PNG 字节。"""
    sid = resolve_session_id(cli, session_id)
    code = _render_page_js(page.schematic_name, page.name, page.width, page.height, out_width)
    res = cli.invoke(sid, code=code, timeout_ms=60000) or {}
    if not res.get("ok"):
        raise EasyEDAError(f"渲染原理图 {page.schematic_name}/{page.name} 失败：{res.get('error')}")
    try:
        return base64.b64decode(res.get("b64") or "")
    except Exception as exc:  # noqa: BLE001
        raise EasyEDAError(f"原理图 PNG 解码失败：{exc}") from exc


# --------------------------------------------------------------------------- #
# 分组算法
# --------------------------------------------------------------------------- #

_POWER_NET_RE = re.compile(
    r"^(?:[ADPS]?GND|GND[A-Z0-9_]*|VSS|VCC[A-Z0-9_]*|VDD[A-Z0-9_]*|VEE|VBUS|VIN[A-Z0-9_]*|"
    r"VREF[+-]?|VM|VTH_[A-Z0-9_]+|VLED|AVDD|DVDD|IOVDD|"
    r"\+?\d+(?:\.\d+)?V\d*|\d+V\d*|3V3A?|5V|12V|24V|36V)$",
    re.I,
)


def is_global_net(net: str, fanout: int = 0) -> bool:
    """判断网络是否属于电源/地等全局网络（不用于功能分组权重）。"""
    if not net:
        return True
    if _POWER_NET_RE.match(net.strip()):
        return True
    return fanout >= 9


def _clean_title(title: str, fallback: str) -> str:
    text = re.sub(r"\s+", " ", (title or "").strip())
    return text or fallback


def _contains_designator(title: str, designator: str) -> bool:
    if not title or not designator:
        return False
    pattern = r"(?<![A-Za-z0-9_])" + re.escape(designator) + r"(?![A-Za-z0-9_])"
    return re.search(pattern, title, re.I) is not None


def _in_rect(x: float, y: float, rect: dict) -> bool:
    # 原理图坐标系 Y 向上：矩形 geometry 的 y 是顶边，向下延伸 height
    return (
        rect["x"] <= x <= rect["x"] + rect["w"]
        and rect["y"] - rect["h"] <= y <= rect["y"]
    )


def _build_groups_from_analysis(raw: dict) -> tuple[ProjectInfo, list[ComponentGroup]]:
    info = _parse_project(raw)
    netlists: dict[str, dict[str, dict]] = raw.get("netlists") or {}
    pages = raw.get("pages") or []

    # 不同原理图可能有相同位号（例如两块板都有 U1），因此所有元数据按原理图分开保存
    comp_meta: dict[tuple[str, str], dict] = {}
    comp_nets: dict[tuple[str, str], list[str]] = {}
    net_members: dict[tuple[str, str], set[str]] = {}
    for sch_uuid, comps in netlists.items():
        if not isinstance(comps, dict):
            continue
        for des, meta in comps.items():
            if not isinstance(meta, dict) or des.startswith("__"):
                continue
            key = (sch_uuid, des)
            comp_meta[key] = meta
            nets = [str(n) for n in (meta.get("nets") or []) if n]
            comp_nets[key] = nets
            for n in nets:
                net_members.setdefault((sch_uuid, n), set()).add(des)

    def make_component(
        des: str, sch_uuid: str, page: SchematicPage | None = None, x: float = 0.0, y: float = 0.0
    ) -> SchComponent:
        meta = comp_meta.get((sch_uuid, des), {})
        return SchComponent(
            designator=des,
            value=str(meta.get("value") or ""),
            footprint=str(meta.get("footprint") or ""),
            device=str(meta.get("device") or ""),
            page=page.name if page else "",
            schematic=page.schematic_name if page else "",
            x=x,
            y=y,
            nets=list(comp_nets.get((sch_uuid, des), [])),
        )

    groups: list[ComponentGroup] = []
    designator_candidates: dict[tuple[str, str], list[tuple[ComponentGroup, SchematicPage, float, float]]] = {}

    # 1) 按图页中的功能分区框归类
    for p in pages:
        page = SchematicPage(
            uuid=str(p.get("uuid") or ""),
            name=str(p.get("name") or ""),
            schematic_uuid=str(p.get("schematicUuid") or ""),
            schematic_name=str(p.get("schematicName") or ""),
            width=float(p.get("width") or 1200),
            height=float(p.get("height") or 900),
        )
        rects = [r for r in (p.get("rects") or []) if r.get("w", 0) > 0 and r.get("h", 0) > 0]
        rects_sorted = sorted(rects, key=lambda r: float(r.get("w", 0)) * float(r.get("h", 0)))
        rect_group: dict[int, ComponentGroup] = {}
        for idx, r in enumerate(rects):
            title = _clean_title(str(r.get("title") or ""), f"{page.name} 分区 {idx + 1}")
            group = ComponentGroup(
                name=title,
                page=page.name,
                schematic=page.schematic_name,
                reason="原理图功能分区框",
            )
            rect_group[id(r)] = group
            groups.append(group)

        for c in p.get("comps") or []:
            des = str(c.get("designator") or "")
            if not des:
                continue
            x, y = float(c.get("x") or 0), float(c.get("y") or 0)
            match = next((r for r in rects_sorted if _in_rect(x, y, r)), None)
            if match is None:
                continue
            key = (page.schematic_uuid, des)
            designator_candidates.setdefault(key, []).append((rect_group[id(match)], page, x, y))

    # 2) 处理多部件/重复位号：优先归入标题里提到该位号的分区，否则取第一个
    placed: set[tuple[str, str]] = set()
    for key, cands in designator_candidates.items():
        sch_uuid, des = key
        chosen = next((c for c in cands if _contains_designator(c[0].name, des)), cands[0])
        group, page, x, y = chosen
        group.components.append(make_component(des, sch_uuid, page, x, y))
        placed.add(key)

    # 3) 兜底：未落在任何分区框内的元器件，按信号网络连接强度归入已有分组
    unplaced = [key for key in comp_meta if key not in placed]
    if unplaced:
        group_by_sch: dict[str, list[ComponentGroup]] = {}
        for g in groups:
            group_by_sch.setdefault(g.schematic, []).append(g)
        # 页面元素里记录位号所在图页与坐标
        loc: dict[tuple[str, str], tuple[SchematicPage, float, float]] = {}
        for p in pages:
            page = SchematicPage(
                uuid=str(p.get("uuid") or ""), name=str(p.get("name") or ""),
                schematic_uuid=str(p.get("schematicUuid") or ""),
                schematic_name=str(p.get("schematicName") or ""),
                width=float(p.get("width") or 1200), height=float(p.get("height") or 900),
            )
            for c in p.get("comps") or []:
                des = str(c.get("designator") or "")
                if des and (page.schematic_uuid, des) not in loc:
                    loc[(page.schematic_uuid, des)] = (page, float(c.get("x") or 0), float(c.get("y") or 0))
        for key in unplaced:
            sch_uuid, des = key
            page, des_x, des_y = loc.get(key, (None, 0.0, 0.0))
            sch_name = page.schematic_name if page else ""
            des_page = page.name if page else ""
            candidates = group_by_sch.get(sch_name, [])
            best_group = None
            best_score = 0.0
            for g in candidates:
                g_des = {c.designator for c in g.components}
                score = 0.0
                for net in comp_nets.get(key, []):
                    members = net_members.get((sch_uuid, net), set())
                    fanout = len(members)
                    if is_global_net(net, fanout) or fanout < 2:
                        continue
                    if members & g_des:
                        score += 1.0 / (fanout - 1)
                if score > best_score:
                    best_score, best_group = score, g
            comp = make_component(des, sch_uuid, page, des_x, des_y)
            if best_group is not None:
                best_group.components.append(comp)
            else:
                target = next(
                    (g for g in groups if g.name.startswith("其他") and g.page == des_page and g.schematic == sch_name),
                    None,
                )
                if target is None:
                    target = ComponentGroup(
                        name=f"{des_page or '未定位'} 其他 / 未分区",
                        page=des_page,
                        schematic=sch_name,
                        reason="按网络连通性兜底分组",
                    )
                    groups.append(target)
                target.components.append(comp)

    # 4) 计算每个分组内的信号网络（排除电源/地等全局网络）
    sch_by_name = {p.schematic_name: p.schematic_uuid for p in info.pages}
    for g in groups:
        sch_uuid = sch_by_name.get(g.schematic, "")
        counts: dict[str, int] = {}
        for c in g.components:
            for net in c.nets:
                counts[net] = counts.get(net, 0) + 1
        signal = []
        for net, cnt in counts.items():
            if cnt < 2:
                continue
            if is_global_net(net, len(net_members.get((sch_uuid, net), ()))):
                continue
            signal.append(net)
        g.signal_nets = sorted(signal, key=lambda n: (-counts[n], n))[:12]
        g.components.sort(key=lambda c: _natural_key(c.designator))

    # 5) 去掉空分组，并按原理图/图页顺序排序
    groups = [g for g in groups if g.components]
    page_index = {p.name: i for i, p in enumerate(info.pages)}
    sch_index = {s.get("name", ""): i for i, s in enumerate(raw.get("schematics") or [])}
    groups.sort(key=lambda g: (sch_index.get(g.schematic, 99), page_index.get(g.page, 99), g.name))
    return info, groups


def _natural_key(text: str) -> list[Any]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", text)]


def analyze_schematic(
    cli: EasyEDACli,
    session_id: str | None = None,
) -> tuple[ProjectInfo, list[ComponentGroup]]:
    """读取当前项目的原理图，并按功能分区与网络连接对元器件分组。"""
    sid = resolve_session_id(cli, session_id)
    raw = cli.invoke(sid, code=_SCH_ANALYZE_JS, timeout_ms=120000) or {}
    return _build_groups_from_analysis(raw)


def groups_to_dict(info: ProjectInfo, groups: list[ComponentGroup]) -> dict:
    return {
        "project": {
            "uuid": info.uuid,
            "name": info.name,
            "pcbs": info.pcbs,
            "schematics": info.schematics,
            "pages": [
                {
                    "uuid": p.uuid, "name": p.name,
                    "schematic": p.schematic_name,
                    "width": p.width, "height": p.height,
                }
                for p in info.pages
            ],
        },
        "groups": [
            {
                "name": g.name,
                "page": g.page,
                "schematic": g.schematic,
                "reason": g.reason,
                "signal_nets": g.signal_nets,
                "components": [
                    {
                        "designator": c.designator,
                        "value": c.value,
                        "footprint": c.footprint,
                        "device": c.device,
                        "nets": c.nets,
                    }
                    for c in g.components
                ],
            }
            for g in groups
        ],
    }


def format_report(info: ProjectInfo, groups: list[ComponentGroup], schematic: str | None = None) -> str:
    lines: list[str] = []
    lines.append(f"项目：{info.name}")
    if info.pcbs:
        lines.append("PCB：" + "、".join(info.pcbs))
    lines.append("原理图：" + "、".join(info.schematics))
    lines.append("图页：" + "、".join(f"{p.name}({p.schematic_name})" for p in info.pages))
    lines.append("")
    current_sch = None
    for g in groups:
        if schematic and g.schematic != schematic:
            continue
        if g.schematic != current_sch:
            current_sch = g.schematic
            lines.append(f"=== 原理图 {current_sch} ===")
        lines.append(f"[{g.page}] {g.name}（{len(g.components)} 个元器件）")
        for c in g.components:
            extra = "  ".join(x for x in (c.value, c.footprint) if x)
            lines.append(f"    {c.designator:<8} {extra}")
        if g.signal_nets:
            lines.append("    主要信号网络：" + "、".join(g.signal_nets))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def format_markdown(info: ProjectInfo, groups: list[ComponentGroup]) -> str:
    lines = [f"# 原理图元器件分组：{info.name}", ""]
    if info.pages:
        lines.append("- 图页：" + "、".join(f"{p.name}（{p.schematic_name}）" for p in info.pages))
    lines.append("")
    for g in groups:
        lines.append(f"## [{g.schematic} / {g.page}] {g.name}")
        lines.append("")
        lines.append("| 位号 | 型号/值 | 封装 | 网络 |")
        lines.append("|---|---|---|---|")
        for c in g.components:
            nets = ", ".join(c.nets[:8])
            lines.append(f"| {c.designator} | {c.value} | {c.footprint} | {nets} |")
        if g.signal_nets:
            lines.append("")
            lines.append("主要信号网络：" + "、".join(g.signal_nets))
        lines.append("")
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="读取嘉立创EDA 当前项目原理图，并把相关元器件按功能分区与连线关系分组")
    parser.add_argument("--session", default=None, help="编辑器会话 ID（默认取当前用户会话）")
    parser.add_argument("--schematic", default=None, help="只输出指定原理图名称的分组")
    parser.add_argument("--json", dest="json_path", default=None, help="把分组结果保存为 JSON 文件")
    parser.add_argument("--md", dest="md_path", default=None, help="把分组结果保存为 Markdown 文件")
    args = parser.parse_args()

    cli = EasyEDACli.detect()
    if cli is None:
        raise SystemExit("未检测到嘉立创EDA 专业版 CLI（lceda-pro / easyeda-pro），请先安装并启动客户端")
    try:
        info, groups = analyze_schematic(cli, args.session)
    except EasyEDAError as exc:
        raise SystemExit(f"读取原理图失败：{exc}")
    if args.schematic:
        groups = [g for g in groups if g.schematic == args.schematic]
    print(format_report(info, groups, args.schematic))
    if args.json_path:
        with open(args.json_path, "w", encoding="utf-8") as f:
            json.dump(groups_to_dict(info, groups), f, ensure_ascii=False, indent=2)
        print(f"已保存 JSON：{args.json_path}")
    if args.md_path:
        with open(args.md_path, "w", encoding="utf-8") as f:
            f.write(format_markdown(info, groups))
        print(f"已保存 Markdown：{args.md_path}")


if __name__ == "__main__":
    main()
