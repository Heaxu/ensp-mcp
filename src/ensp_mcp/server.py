"""eNSP 一站式 MCP：搭拓扑 + 配设备。

拓扑侧全是离线的文件操作，不需要开 eNSP；设备侧要求 eNSP 已启动
且目标设备已开机（图标变绿）。
"""

from __future__ import annotations

import json
import os
import asyncio
import functools
import ipaddress
import re
import threading
from contextlib import asynccontextmanager
from typing import Any

from mcp.server.fastmcp import FastMCP

from . import annotations, catalog, console, doctor, export, layout, render, validate, xmlio
from .topo import Topology, TopologyError

pool = console.ConsolePool()


@asynccontextmanager
async def _lifespan(app):
    try:
        yield {}
    finally:
        await pool.close_all()


mcp = FastMCP("eNSP MCP", lifespan=_lifespan)
_file_lock = threading.RLock()


def _serialised(function):
    @functools.wraps(function)
    def wrapped(*args, **kwargs):
        with _file_lock:
            return function(*args, **kwargs)
    return wrapped

# topo_* 工具用过的最后一个拓扑，供 device_* 按设备名找 console 端口时兜底
_last_topo: str | None = None


def _dump(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _ok(**payload: Any) -> str:
    return _dump({"ok": True, **payload})


def _err(message: str, **extra: Any) -> str:
    return _dump({"ok": False, "error": message, **extra})


def _load(path: str) -> Topology:
    global _last_topo
    if not os.path.exists(path):
        raise TopologyError(f"找不到文件 {path}。先用 topo_create 建一个，或检查路径。")
    topo = Topology.load(path)
    _last_topo = os.path.abspath(path)
    return topo


def _save(topo: Topology, path: str) -> None:
    global _last_topo
    topo.save(path)
    _last_topo = os.path.abspath(path)


# ---------------------------------------------------------------------------
# 设备库
# ---------------------------------------------------------------------------


@mcp.tool()
@_serialised
def list_models(category: str = "", model: str = "", topo_path: str = "") -> str:
    """列出 eNSP 支持的设备型号，以及每种型号的接口清单。

    搭拓扑前先调这个，就知道有哪些型号可选、每个型号有几个口、口叫什么名字。
    连线时 fromPort / toPort 填的就是这里的接口名。

    Args:
        category: 只看某一类，可选 AR（路由器）、LSW（交换机）、WLAN（无线）、
            FW（防火墙）、CLIENT（终端）、OTHER（其它）。留空看全部。
        model: 只看某一个型号，例如 "S5700"。填了会连完整接口列表一起返回。
        topo_path: 可选。给一份现成 .topo，会顺带核对内置型号表和这份文件
            里实际写出的接口布局是否一致，用于确认 eNSP 版本差异。
    """
    try:
        if model:
            spec = catalog.get_model(model)
            payload = spec.describe()
            payload["advisory"] = catalog.advisory(spec.name)
            if spec.settings_kind:
                payload["settingsFields"] = list(
                    catalog.SETTINGS_FIELDS.get(spec.settings_kind, ())
                )
            result = {"model": payload}
            if topo_path:
                learned = catalog.learn_models_from_topo(topo_path)
                selected = {k: v for k, v in learned.items() if k.lower() == model.lower()}
                result["catalogCheck"] = {"modelsInFile": sorted(selected), "differences": catalog.diff_against_builtin(selected)}
            return _ok(**result)

        models = []
        for spec in catalog.sort_models():
            if category and spec.category.upper() != category.upper():
                continue
            models.append(
                {
                    "model": spec.name,
                    "category": spec.category,
                    "categoryLabel": catalog.CATEGORY_LABELS.get(spec.category, ""),
                    "portCount": spec.port_count,
                    "portsPreview": [p.name for p in spec.ports[:3]],
                    "hasConsole": spec.has_console,
                    "note": spec.note,
                    "advisory": catalog.advisory(spec.name),
                }
            )

        defaults = {
            key: value
            for key, value in catalog.CATEGORY_DEFAULTS.items()
            if not category or key.upper() == category.upper()
        }
        result: dict[str, Any] = {
            "count": len(models),
            "models": models,
            "categoryDefaults": defaults,
            "selectionPolicy": "显式 model 始终按指定型号创建；没有硬性型号要求时采用 categoryDefaults。",
        }
        if topo_path:
            learned = catalog.learn_models_from_topo(topo_path)
            result["catalogCheck"] = {
                "modelsInFile": sorted(learned),
                "differences": catalog.diff_against_builtin(learned) or ["无差异"],
            }
        return _ok(**result)
    except (KeyError, ValueError, OSError) as exc:
        return _err(str(exc))


# ---------------------------------------------------------------------------
# 拓扑
# ---------------------------------------------------------------------------


@mcp.tool()
@_serialised
def topo_create(path: str, overwrite: bool = False) -> str:
    """新建一个空的 .topo 文件。

    Args:
        path: 要写到哪，例如 "D:/work/campus.topo"。
        overwrite: 目标已存在时是否覆盖，默认不覆盖。
    """
    try:
        if os.path.exists(path) and not overwrite:
            return _err(f"{path} 已经存在。要覆盖就把 overwrite 设成 true。")
        topo = Topology()
        _save(topo, path)
        return _ok(path=os.path.abspath(path), deviceCount=0, linkCount=0)
    except (OSError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@_serialised
def topo_inspect(path: str) -> str:
    """读一份 .topo，返回设备清单、链路清单和每台设备的空闲接口。

    每台设备会带上 consolePort，那就是 device_* 工具要用的端口号。
    """
    try:
        topo = _load(path)
        model_advisories = []
        for model_name in dict.fromkeys(device.model for device in topo.devices):
            try:
                policy = catalog.advisory(model_name)
            except (KeyError, ValueError):
                continue
            if policy["selectionTier"] == "conditional" or policy["runtimePrerequisites"]:
                model_advisories.append(policy)
        return _ok(
            path=os.path.abspath(path),
            **topo.summary(),
            annotations=annotations.summary(topo),
            modelAdvisories=model_advisories,
        )
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


@mcp.tool()
@_serialised
def topo_add_devices(path: str, devices: list[dict]) -> str:
    """往拓扑里批量加设备。

    Args:
        path: .topo 文件路径。
        devices: 设备列表，每项支持这些字段：

            - model（必填）：型号，见 list_models。
            - name：设备名，省略则按 eNSP 习惯自动编号（S5700 叫 LSW1、
              AR2220 叫 AR1，重名自动往后排）。
            - count：一次加几台，默认 1；配合省略 name 可以批量生成。
            - x / y：画布坐标，省略则先堆在原点，之后跑 topo_layout 自动摆开。
            - settings：终端类设备的初始参数，PC/Server 可填
              {"ip": "...", "mask": "...", "gateway": "..."}，
              AP 可填 {"mac": "...", "sn": "..."}。具体字段见
              list_models 返回的 settingsFields。

        举例：[{"model": "S5700", "name": "Core", "count": 2},
              {"model": "PC", "settings": {"ip": "192.168.1.10"}}]

    console 端口会自动从 2000 起顺序分配，不会和已有设备冲突。
    """
    try:
        topo = _load(path)
        added = []
        advisories = []
        if not devices:
            return _err("devices 不能为空。")
        for entry in devices:
            if not isinstance(entry, dict) or not entry.get("model"):
                return _err(f"每一项都要有 model 字段，收到 {entry!r}")
            count = entry.get("count", 1)
            if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 1000:
                return _err("count 必须是 1–1000 的整数。")
            if len(topo.devices) + count > 1000:
                return _err("单个拓扑最多支持 1000 台设备。")
            base_name = entry.get("name")
            if base_name is not None and (not isinstance(base_name, str) or not base_name.strip()):
                return _err("name 必须是非空文本。")
            if entry.get("settings") is not None and not isinstance(entry["settings"], dict):
                return _err("settings 必须是对象。")
            for n in range(count):
                name = base_name
                if name and count > 1:
                    name = topo.unique_name(f"{base_name}{n + 1}")
                elif name and topo.has(name):
                    return _err(f"设备名 {name!r} 已存在，换个名字或省略 name 让它自动编号。")
                device = topo.add_device(
                    model_name=entry["model"],
                    name=name,
                    cx=entry.get("x"),
                    cy=entry.get("y"),
                    settings=entry.get("settings"),
                )
                added.append(
                    {
                        "name": device.name,
                        "model": device.model,
                        "consolePort": device.com_port or None,
                        "ports": device.spec.port_count,
                    }
                )
                policy = catalog.advisory(device.model)
                if (policy["selectionTier"] == "conditional" or policy["runtimePrerequisites"]) and not any(
                    item["model"] == policy["model"] for item in advisories
                ):
                    advisories.append(policy)
        _save(topo, path)
        return _ok(added=added, deviceCount=len(topo.devices), advisories=advisories)
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


@mcp.tool()
@_serialised
def topo_connect(path: str, links: list[dict]) -> str:
    """批量连线。

    Args:
        path: .topo 文件路径。
        links: 链路列表，每项支持：

            - from / to（必填）：两端设备名。
            - fromPort / toPort：接口名（"GE0/0/1"、"GigabitEthernet0/0/1"
              都认）或接口序号。省略则自动挑该设备第一个空闲口。
            - lineType：线型，默认按接口类型自动判断（串口给 Serial，
              其余给 Copper）。也可显式写 Copper / Fiber / Serial。

        举例：[{"from": "Core1", "to": "Core2", "fromPort": "GE0/0/1",
               "toPort": "GE0/0/1"},
              {"from": "Core1", "to": "PC1"}]

    一个接口只能连一条线，重复占用会直接报错并指出是哪个口。
    """
    try:
        topo = _load(path)
        made = []
        for entry in links:
            if not isinstance(entry, dict) or not entry.get("from") or not entry.get("to"):
                return _err(f"每一项都要有 from 和 to，收到 {entry!r}")
            link, src_port, dst_port = topo.connect(
                src_name=entry["from"],
                dst_name=entry["to"],
                src_port=entry.get("fromPort"),
                dst_port=entry.get("toPort"),
                line_type=entry.get("lineType"),
            )
            made.append(
                {
                    "from": entry["from"],
                    "fromPort": src_port.name,
                    "to": entry["to"],
                    "toPort": dst_port.name,
                    "lineType": link.line_type,
                }
            )
        _save(topo, path)
        return _ok(connected=made, linkCount=len(topo.links))
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


@mcp.tool()
@_serialised
def topo_remove(path: str, devices: list[str] | None = None, links: list[dict] | None = None) -> str:
    """删设备或删连线。

    Args:
        path: .topo 文件路径。
        devices: 要删的设备名列表，删设备会连带删掉它身上所有的线。
        links: 要断开的链路，每项 {"from": "A", "to": "B"}。
    """
    try:
        topo = _load(path)
        removed_devices = []
        removed_links = 0
        for name in devices or []:
            removed_devices.append(topo.remove_device(name).name)
        for entry in links or []:
            removed_links += topo.disconnect(entry["from"], entry["to"])
        _save(topo, path)
        return _ok(
            removedDevices=removed_devices,
            removedLinks=removed_links,
            deviceCount=len(topo.devices),
            linkCount=len(topo.links),
        )
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


@mcp.tool()
@_serialised
def topo_layout(
    path: str,
    mode: str = "layered",
    groups: list[list[str]] | None = None,
    root: str = "",
    columns: int = 0,
    zones: list[dict] | None = None,
    replace_annotations: bool = False,
    include_unassigned: bool = True,
    zone_columns: int = 0,
    allow_annotation_desync: bool = False,
) -> str:
    """自动排布设备坐标，不用手工填 x/y。

    Args:
        path: .topo 文件路径。
        mode: 布局方式。

            - layered（默认）：按连线关系自动分层，出口在上、终端在下，
              最贴近常见的园区网拓扑图。
            - tree：从 root 出发按层级展开。
            - grid：网格铺开，适合还没连线的时候。
            - ring：环形，适合环网。
        groups: 只在 layered 下有效。手工指定每一层放哪些设备，
            例如 [["Internet"], ["AR1"], ["Core1","Core2"]]。
            没列进去的设备会自动补到最后一层。
        root: 只在 tree 下有效，指定树根设备名。省略则挑连线最多的那台。
        columns: 只在 grid 下有效，每行几台。省略则自动取平方根。
        zones: 可选的分区列表。每项包含 title（或 name）、devices，可选
            color（#RRGGBB）和 columns。给了 zones 后会使用分区布局，
            mode/groups/root/columns 不再参与排布。
        replace_annotations: 拓扑已有背景图形或文字时，是否明确清空并按 zones
            重建。默认拒绝覆盖，因为 eNSP 标注没有稳定 ID，无法可靠区分手工项。
        include_unassigned: zones 未包含的设备是否自动放入“未分区”背景框，默认是。
        zone_columns: 整体画布每行放几个分区；0 表示自动。
        allow_annotation_desync: 普通布局遇到已有标注时是否仍移动设备。默认否，
            避免背景框和文字留在旧位置；仅在确认标注无需同步时才设为 true。
    """
    try:
        topo = _load(path)
        if zones is not None:
            result = annotations.apply_zones(
                topo,
                zones,
                replace_annotations=replace_annotations,
                include_unassigned=include_unassigned,
                zone_columns=zone_columns or None,
            )
        else:
            has_annotations = bool(
                list(topo.root.iterfind("./shapes/*"))
                or list(topo.root.iterfind("./txttips/*"))
            )
            if has_annotations and not allow_annotation_desync:
                return _err(
                    "拓扑已有背景图形或文字；普通布局只移动设备，会导致标注错位。"
                    "请使用 zones 重建分区，或确认这些标注无需同步后设置 "
                    "allow_annotation_desync=true。"
                )
            result = layout.apply(
                topo,
                mode=mode,
                groups=groups,
                root=root or None,
                columns=columns or None,
            )
        reset_count = layout.reset_link_labels(topo)
        result["linkLabelsReset"] = reset_count
        _save(topo, path)
        return _ok(**result)
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


@mcp.tool()
@_serialised
def topo_validate(path: str) -> str:
    """检查拓扑有没有问题，建议在交给 eNSP 打开之前跑一次。

    errors 会让 eNSP 打开异常或链路失效，必须改；warnings 只是提醒。
    查的内容包括：设备重名、接口序号越界、一个口接了多条线、
    console 端口冲突、孤立设备、图标/文字/背景框重叠，以及条件型号风险。
    """
    try:
        topo = _load(path)
        return _ok(**validate.check(topo))
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


@mcp.tool()
@_serialised
def topo_render(path: str, out_path: str = "", scale: float = 1.0, show_ports: bool = True) -> str:
    """可选：把拓扑画成辅助 PNG，不用开 eNSP 就能粗看布局。

    PNG 不是 eNSP 原生界面，也不能证明 VirtualBox、镜像或设备能启动；
    正常建图和验收流程不依赖它。

    Args:
        path: .topo 文件路径。
        out_path: 图片输出路径，省略则和 .topo 同名同目录，扩展名换成 .png。
        scale: 缩放比例，设备多、连线挤的时候调大到 1.5 左右。
        show_ports: 是否在连线两端标出接口名，默认标。
    """
    try:
        topo = _load(path)
        target = out_path or os.path.splitext(path)[0] + ".png"
        return _ok(**render.render(topo, target, scale=scale, show_ports=show_ports))
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


# ---------------------------------------------------------------------------
# eNSP / VirtualBox 启动前检查
# ---------------------------------------------------------------------------


@mcp.tool()
@_serialised
def environment_check(
    path: str = "", models: list[str] | None = None, ensp_home: str = ""
) -> str:
    """只读检查 eNSP、VirtualBox、模板机和设备镜像，不启动或修改任何虚拟机。

    检查结果的 readyForTopology=true 才表示这份拓扑的已知前置条件
    已满足。检查会识别 VirtualBox 版本、Hyper-V/VBS 冲突、Host-Only 网卡、
    AR/WLAN 基机、SVRP 镜像和 USG6000V 镜像/注册状态。

    Args:
        path: 可选的 .topo。给出后按其中实际型号判断 readyForTopology。
        models: 可选的计划型号列表；还没创建拓扑时可先检查，例如
            ["AR2220", "USG5500"]。与 path 同时给出时合并检查。
        ensp_home: 可选的 eNSP 安装目录；省略时从环境、注册表和常见目录查找。
    """
    try:
        if models is not None and not isinstance(models, list):
            return _err("models 必须是型号名称列表。")
        if models is not None and any(
            not isinstance(model, str) or not model.strip() for model in models
        ):
            return _err("models 中每一项都必须是非空型号名称。")
        return _dump(doctor.inspect_environment(path, ensp_home, models))
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


@mcp.tool()
@_serialised
def topo_export(path: str, format: str = "mermaid", out_path: str = "") -> str:
    """把拓扑导成写文档用得上的格式。

    Args:
        path: .topo 文件路径。
        format: mermaid（流程图源码）、drawio（可导入 draw.io）、
            csv（设备表 + 接口连接表）。
        out_path: 输出文件路径，省略则只把内容返回、不落盘。
            csv 会写成两个文件，分别加 _devices / _links 后缀。
    """
    try:
        topo = _load(path)
        fmt = format.lower()
        if fmt not in export.FORMATS:
            return _err(f"format 只能是 {', '.join(export.FORMATS)}，收到 {format!r}")

        if fmt == "csv":
            tables = export.to_csv(topo)
            written = {}
            if out_path:
                stem = os.path.splitext(out_path)[0]
                for key, content in tables.items():
                    target = f"{stem}_{key}.csv"
                    xmlio.atomic_write(target, content, encoding="utf-8-sig")
                    written[key] = os.path.abspath(target)
            return _ok(format=fmt, files=written or None, devices=tables["devices"], links=tables["links"])

        content = export.to_mermaid(topo) if fmt == "mermaid" else export.to_drawio(topo)
        written_path = None
        if out_path:
            xmlio.atomic_write(out_path, content)
            written_path = os.path.abspath(out_path)
        return _ok(format=fmt, file=written_path, content=content)
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


# ---------------------------------------------------------------------------
# 设备配置
# ---------------------------------------------------------------------------


def _resolve_target(target: str, topo_path: str = "") -> tuple[int, str]:
    text = str(target).strip()
    if text.isdigit():
        port = int(text)
        if not 1 <= port <= 65535:
            raise TopologyError("console 端口必须在 1–65535 之间。")
        return port, text
    path = topo_path or _last_topo
    if not path:
        raise TopologyError("按设备名连接需要 topo_path，或先调用 topo_inspect。")
    device = Topology.load(path).find(text)
    if not 1 <= device.com_port <= 65535:
        raise TopologyError(f"{device.name} 没有可用的 console 端口。")
    return device.com_port, device.name


def _failure(exc: Exception) -> str:
    payload = {"code": getattr(exc, "code", "invalid_request")}
    if isinstance(exc, console.ConsoleError) and exc.partial_output:
        payload["partialOutput"] = exc.partial_output
    return _err(str(exc), **payload)


@asynccontextmanager
async def _connection(target, topo_path, host, username, password, new_password):
    credentials = console.validate_credentials(username, password, new_password)
    port, label = _resolve_target(target, topo_path)
    if not host.strip() or any(ord(c) < 33 for c in host):
        raise ValueError("host 必须是有效的主机名或 IP 地址。")
    async with pool.lock_for(port, host):
        device = await pool.acquire(port, host, credentials=credentials, new_password=new_password)
        yield device, port, label


def _validate_commands(commands: list[str]) -> list[str]:
    if not commands or len(commands) > 10000:
        raise ValueError("commands 必须包含 1–10000 条命令。")
    for command in commands:
        if not isinstance(command, str) or any(ord(c) < 32 for c in command):
            raise ValueError("每条命令必须是单行文本，不能包含控制字符。")
    active = [c.strip() for c in commands if c.strip() and not c.strip().startswith(("#", "!"))]
    if not active:
        raise ValueError("没有可执行的命令。")
    return active


async def _execute(device, commands, save, stop_on_error, confirm="Y") -> dict:
    results = await device.send_many(commands, confirm=confirm, stop_on_error=stop_on_error)
    failures = [r for r in results if r["error"]]
    saved = None
    save_status = {"requested": save, "status": "not_requested"}
    if save:
        if failures or len(results) != len(commands):
            save_status["status"] = "skipped_due_to_errors"
        else:
            try:
                saved = await device.save_config()
                save_status.update(status="saved", ok=True)
            except console.ConsoleError as exc:
                save_status.update(status="failed", ok=False, code=exc.code, error=str(exc), output=exc.partial_output)
    ok = not failures and len(results) == len(commands) and save_status["status"] != "failed"
    payload = {"ok": ok, "results": results, "failures": failures, "errorCount": len(failures) + int(save_status["status"] == "failed"),
               "executedCount": len(results), "requestedCount": len(commands), "stoppedEarly": len(results) < len(commands),
               "saved": saved, "saveStatus": save_status,
               "view": device.prompt.view if device.prompt else "unknown", "hostname": device.prompt.hostname if device.prompt else None}
    if not ok:
        payload["error"] = "部分命令或保存未成功；请检查 results 和 saveStatus。"
    return payload


@mcp.tool()
async def device_exec(target: str, commands: list[str], topo_path: str = "", host: str = "127.0.0.1",
                      view: str = "keep", save: bool = False, username: str = "", password: str = "",
                      new_password: str = "", stop_on_error: bool = True, confirm: str = "Y") -> str:
    """在已启动的 eNSP 设备 console 上逐条执行命令。

    target 为设备名（配 topo_path）或端口号。view 为 keep/user/system。
    username/password 用于需要登录的 console，只有密码的 console 可只给 password。
    new_password 仅在设备要求初次设置或修改密码时使用；不主动修改已有密码。
    stop_on_error 默认遇错停止；失败时不 save。confirm 为 Y/N/YES/NO。
    返回 ok、逐条 results、errorCount、stoppedEarly 和 saveStatus；超时断线不会重试命令。
    """
    try:
        commands = _validate_commands(commands)
        if view not in ("keep", "user", "system"):
            return _err("view 只能是 keep / user / system。")
        if confirm.upper() not in ("Y", "N", "YES", "NO"):
            return _err("confirm 只能是 Y / N / YES / NO。")
        async with _connection(target, topo_path, host, username, password, new_password) as (device, port, label):
            if view == "user":
                await device.to_user_view()
            elif view == "system":
                await device.to_system_view()
            payload = await _execute(device, commands, save, stop_on_error, confirm)
        return _dump({"device": label, "consolePort": port, **payload})
    except (console.ConsoleError, ValueError, KeyError, TypeError, OSError) as exc:
        return _failure(exc)


def _config_commands(config: str) -> list[str]:
    commands = []
    boundary = False
    for raw in config.splitlines():
        line = raw.strip()
        if not line or line.startswith("!"):
            continue
        if line.startswith("#"):
            boundary = bool(commands) if line == "#" else boundary
            continue
        if line == "return":
            boundary = bool(commands)
            continue
        if line == "system-view" and not commands:
            continue
        if boundary:
            commands.extend(["return", "system-view"])
            boundary = False
        commands.append(line)
    return _validate_commands(commands)


@mcp.tool()
async def device_push_config(target: str, config: str = "", config_file: str = "", topo_path: str = "",
                             host: str = "127.0.0.1", save: bool = True, username: str = "", password: str = "",
                             new_password: str = "", stop_on_error: bool = True) -> str:
    """从文本或 UTF-8 .cfg 下发配置，config/config_file 必须且只能选一个。

    自动进入系统视图，支持带 # 分段的 display current-configuration 配置文本，
    分段时退出子视图再进入系统视图。默认遇错停止且不保存；不会自动回滚已生效配置。
    username/password/new_password 与 device_exec 相同。save 默认 true。
    CE 提示符标记存在未提交改动时，保存前先 commit；任何保存异常都返回失败状态。
    """
    try:
        if bool(config) == bool(config_file):
            return _err("config 和 config_file 必须给一个，且只给一个。")
        if config_file:
            with open(config_file, "r", encoding="utf-8-sig") as handle:
                config = handle.read()
        commands = _config_commands(config)
        async with _connection(target, topo_path, host, username, password, new_password) as (device, port, label):
            await device.to_system_view()
            payload = await _execute(device, commands, save, stop_on_error)
        return _dump({"device": label, "consolePort": port, "lineCount": len(commands), **payload})
    except (console.ConsoleError, ValueError, KeyError, TypeError, OSError) as exc:
        return _failure(exc)


@mcp.tool()
async def device_fetch_config(target: str, topo_path: str = "", host: str = "127.0.0.1", save_to: str = "",
                              compare_with: str = "", username: str = "", password: str = "", new_password: str = "") -> str:
    """读回运行配置；save_to 可保存 UTF-8 文件，compare_with 可与基线文件比较。

    diff 同时提供 identical、onlyOnDevice、onlyInFile 和带上下文的 unifiedDiff，
    保留行顺序及重复行。命令失败或超时不写出配置文件。登录参数与 device_exec 相同。
    """
    try:
        baseline = None
        if compare_with:
            with open(compare_with, "r", encoding="utf-8-sig") as handle:
                baseline = handle.read()
        async with _connection(target, topo_path, host, username, password, new_password) as (device, port, label):
            await device.to_user_view()
            text = await device.send("display current-configuration", timeout=25.0)
        error = console._error_in(text)
        if error:
            return _err(error, code="command_failed", output=text)
        if not text.strip():
            return _err("设备未返回配置内容。", code="empty_configuration")
        payload = {"device": label, "consolePort": port, "config": text, "lineCount": len(text.splitlines())}
        if baseline is not None:
            payload["diff"] = console.compare_configs(baseline, text)
        if save_to:
            xmlio.atomic_write(save_to, text + "\n")
            payload["savedTo"] = os.path.abspath(save_to)
        return _ok(**payload)
    except (console.ConsoleError, ValueError, KeyError, TypeError, OSError) as exc:
        return _failure(exc)


def _destination(value: str) -> str:
    if not value or len(value) > 253 or any(ord(c) < 33 for c in value):
        raise ValueError("destination 必须是单个 IP 地址或主机名。")
    try:
        ipaddress.ip_address(value)
        return value
    except ValueError:
        labels = value.rstrip(".").split(".")
        if not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label) for label in labels):
            raise ValueError("destination 必须是单个 IP 地址或主机名。")
        return value


@mcp.tool()
async def device_probe(target: str, action: str = "ping", destination: str = "", count: int = 5,
                       topo_path: str = "", host: str = "127.0.0.1", username: str = "", password: str = "",
                       new_password: str = "") -> str:
    """设备连通性和状态查询。action: ping/tracert/interfaces/arp/mac/route/vlan/ospf。

    ping/tracert 需要 destination；ping count 为 1–100。ping 返回统计和 reachable，
    无法解析时 reachable 为 null；其他查询返回 output 原文。ok 表示命令执行状态，
    ping 是否连通看 parsed.reachable。登录参数与 device_exec 相同。
    """
    try:
        commands = {"interfaces": "display ip interface brief", "arp": "display arp", "mac": "display mac-address",
                    "route": "display ip routing-table", "vlan": "display vlan", "ospf": "display ospf peer brief"}
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 100:
            return _err("count 必须是 1–100 的整数。")
        timeout = None
        if action in ("ping", "tracert"):
            destination = _destination(destination)
            command = f"ping -c {count} {destination}" if action == "ping" else f"tracert {destination}"
            timeout = max(25.0, count * 5.0 + 5.0) if action == "ping" else 180.0
        elif action in commands:
            command = commands[action]
        else:
            return _err("不支持的 action。")
        async with _connection(target, topo_path, host, username, password, new_password) as (device, port, label):
            await device.to_user_view()
            output = await device.send(command, timeout=timeout)
        error = console._error_in(output)
        payload = {"device": label, "consolePort": port, "action": action, "command": command, "output": output}
        if error:
            return _err(error, code="command_failed", **payload)
        if action == "ping":
            payload["parsed"] = console.parse_ping(output)
        return _ok(**payload)
    except (console.ConsoleError, ValueError, KeyError, TypeError, OSError) as exc:
        return _failure(exc)


@mcp.tool()
async def device_sessions(action: str = "list", target: str = "", host: str = "127.0.0.1") -> str:
    """查看或关闭 console 会话。action 为 list/close/close_all。

    close 时 target 为端口号。后台每 30 秒回收空闲超过 5 分钟的连接；
    服务退出时关闭所有连接。关闭操作等待该连接正在执行的命令结束。
    """
    try:
        if action == "list":
            await pool.reap_expired()
            return _ok(sessions=pool.sessions())
        if action == "close":
            if not target.isdigit():
                return _err("target 必须是 console 端口号。")
            port, _ = _resolve_target(target)
            return _ok(closed=await pool.close(port, host), port=port)
        if action == "close_all":
            return _ok(closed=await pool.close_all())
        return _err("action 只能是 list / close / close_all。")
    except (console.ConsoleError, ValueError, OSError) as exc:
        return _failure(exc)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
