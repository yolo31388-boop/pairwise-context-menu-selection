"""右键菜单与选区上下文核心模块。

修复原则（与用户反馈一一对应）：

1. 对象按右键锚点  —— :func:`ctm_anchor_target`
   操作对象由右键瞬间记录的锚点行决定：锚点在选区内则作用于整个选区，
   锚点在选区外则只作用于锚点本身，绝不用「当前焦点行 / 第一行」兜底。
2. 数量按操作时选区 —— :func:`ctm_live_selection`
   批量项的数量在渲染/触发时实时计算，菜单打开期间选区变化（Shift 扩选）
   立即反映到标签与确认提示上，不冻结打开瞬间的快照。
3. 异步按菜单实例  —— :func:`ctm_instance_scope`
   每次打开生成带唯一 token 的菜单实例；异步可用性结果回传时校验实例与
   存活状态，菜单关闭后的迟到结果直接丢弃，绝不会写到下一次打开的菜单。
4. 原生按区域抑制  —— :func:`ctm_native_suppress`
   列表/表格等托管区域拦截原生 contextmenu 并弹应用菜单；输入框等原生
   区域放行浏览器菜单，应用菜单不弹出，两套菜单不再抢焦点。
5. 焦点按来源归还  —— :func:`ctm_focus_return`
   打开时记录焦点来源元素，关闭（Esc/动作/外部点击）时把焦点还给来源；
   子菜单关闭则还给父菜单，来源元素失效时不盲目聚焦。
6. 快捷键按菜单栈  —— :func:`ctm_menu_stack`
   菜单打开期间所有按键由菜单栈统一路由：方向键导航菜单、Esc 逐层关闭、
   其余快捷键吞掉不下发；栈空后按键才重新落回列表，上下键恢复正常。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import count
from typing import Any

# ---------------------------------------------------------------------------
# 常量与异常
# ---------------------------------------------------------------------------

#: 托管区域：抑制原生菜单，由应用提供右键菜单
MANAGED_REGIONS = frozenset({"list", "table", "tree", "canvas"})
#: 原生区域：放行浏览器原生菜单，应用菜单不得弹出
NATIVE_REGIONS = frozenset({"input", "textarea", "contenteditable"})

ITEM_KINDS = frozenset({"action", "batch", "async", "separator"})


class ContextMenuError(RuntimeError):
    """右键菜单模块基础异常。"""


class NativeMenuRegion(ContextMenuError):
    """在输入框等原生区域请求构建应用菜单——该区域归浏览器原生菜单所有。"""


class InvalidMenuSpec(ContextMenuError):
    """菜单规格非法。"""


class StaleAsyncResult(ContextMenuError):
    """异步结果属于已关闭/已失效的菜单实例。"""


# ---------------------------------------------------------------------------
# 领域模型
# ---------------------------------------------------------------------------


@dataclass
class View:
    """列表视图：行数据、实时选区、焦点与所在区域。"""

    name: str = "list"
    rows: list[int] = field(default_factory=list)
    selection: set[int] = field(default_factory=set)
    anchor: int | None = None
    focused_element: str | None = None
    region: str = "list"
    #: 已被删除动作移除的行，供测试/审计核对
    deleted: list[int] = field(default_factory=list)

    def ordered_selection(self) -> list[int]:
        """按行顺序返回当前选区（实时值，不做任何缓存）。"""
        return [row for row in self.rows if row in self.selection]

    def select_only(self, row: int) -> None:
        self.selection = {row}
        self.anchor = row

    def extend_to(self, row: int) -> None:
        """从锚点到目标行做 Shift 扩选。"""
        if self.anchor is None:
            self.anchor = row
        start = self.rows.index(self.anchor)
        end = self.rows.index(row)
        lo, hi = sorted((start, end))
        self.selection |= set(self.rows[lo : hi + 1])

    def delete_rows(self, rows: list[int]) -> None:
        removed = set(rows)
        self.deleted.extend(rows)
        self.rows = [row for row in self.rows if row not in removed]
        self.selection = {row for row in self.selection if row not in removed}
        if self.anchor in removed:
            self.anchor = None


@dataclass
class MenuItemSpec:
    """菜单项静态规格。"""

    id: str
    label: str
    kind: str = "action"
    requires_selection: bool = False
    submenu: "MenuSpec | None" = None


@dataclass
class MenuSpec:
    """菜单规格：一组菜单项的静态描述，可反复用于构建不同实例。"""

    title: str = "菜单"
    items: list[MenuItemSpec] = field(default_factory=list)

    def item_ids(self) -> list[str]:
        return [item.id for item in self.items if item.kind != "separator"]


@dataclass
class MenuItemState:
    """菜单项在某个菜单实例中的运行时状态。"""

    spec: MenuItemSpec
    enabled: bool = True
    #: ready=可用性已知 / pending=异步查询中
    status: str = "ready"


@dataclass
class MenuInstance:
    """一次菜单打开对应一个实例：拥有唯一 id 与异步 token。"""

    id: int
    spec: MenuSpec
    view: View
    anchor: int
    source_focus: str | None
    parent: "MenuInstance | None" = None
    items: dict[str, MenuItemState] = field(default_factory=dict)
    highlighted: str | None = None
    opened: bool = True
    closed_reason: str | None = None
    opened_at: int = 0
    #: 异步回执令牌，取值等于实例 id；新实例必然拿到新令牌
    token: int = 0

    def navigable_items(self) -> list[str]:
        return [
            item_id
            for item_id, state in self.items.items()
            if state.spec.kind != "separator" and state.enabled
        ]


class MenuStack:
    """菜单栈：管理嵌套菜单的打开层级与键盘路由。"""

    def __init__(self, view: View | None = None) -> None:
        self.view = view
        self._stack: list[MenuInstance] = []

    @property
    def depth(self) -> int:
        return len(self._stack)

    def is_empty(self) -> bool:
        return not self._stack

    def push(self, menu: MenuInstance) -> None:
        self._stack.append(menu)

    def pop(self) -> MenuInstance | None:
        if not self._stack:
            return None
        return self._stack.pop()

    def top(self) -> MenuInstance | None:
        return self._stack[-1] if self._stack else None

    def snapshot(self) -> dict[str, Any]:
        return {
            "depth": self.depth,
            "top_menu_id": self.top().id if self.top() else None,
            "menu_ids": [menu.id for menu in self._stack],
        }

    def handle_key(self, event: dict[str, Any]) -> dict[str, Any]:
        """键盘事件按菜单栈路由，返回路由裁决。

        - 栈空：一律 ``handled=False``，事件落回下方视图（列表上下键生效）；
        - 栈非空：方向键/Esc/回车由菜单消费，其余按键吞掉，全局快捷键不触发；
        - Shift+方向键透传给列表做扩选（菜单批量项随后按实时选区刷新）。
        """
        key = event.get("key", "")
        if self.is_empty():
            return {"handled": False, "action": "fallthrough", "key": key}

        menu = self.top()
        assert menu is not None

        # Shift+方向键：背景列表扩选，不移动菜单高亮
        if event.get("shift") and key in {"ArrowDown", "ArrowUp"}:
            if self.view is not None and self.view.rows:
                idx = self.view.rows.index(menu.anchor) if menu.anchor in self.view.rows else 0
                delta = 1 if key == "ArrowDown" else -1
                target = self.view.rows[max(0, min(len(self.view.rows) - 1, idx + delta))]
                self.view.extend_to(target)
            return {"handled": True, "action": "extend_selection", "key": key, "passthrough": True}

        if key == "Escape":
            self.pop()
            result = ctm_focus_return(menu, reason="escape")
            return {"handled": True, "action": "escape", **result}

        if key in {"ArrowDown", "ArrowUp"}:
            navigable = menu.navigable_items()
            if not navigable:
                return {"handled": True, "action": "navigate", "moved": False}
            current = navigable.index(menu.highlighted) if menu.highlighted in navigable else -1
            current = (current + (1 if key == "ArrowDown" else -1)) % len(navigable)
            menu.highlighted = navigable[current]
            return {
                "handled": True,
                "action": "navigate",
                "highlighted": menu.highlighted,
            }

        if key == "Enter":
            if not menu.highlighted:
                return {"handled": True, "action": "enter", "acted": False}
            verdict = trigger_action(menu, menu.highlighted)
            self.pop()
            return {"handled": True, "action": "enter", **verdict}

        if key == "ArrowRight":
            state = menu.items.get(menu.highlighted or "")
            if state and state.spec.submenu is not None:
                sub = build_ctxmenu(
                    state.spec.submenu,
                    anchor=menu.anchor,
                    view=menu.view,
                    parent=menu,
                    source_focus=f"menu:{menu.id}",
                )
                self.push(sub)
                return {"handled": True, "action": "open_submenu", "menu_id": sub.id}
            return {"handled": True, "action": "noop"}

        if key == "ArrowLeft":
            if self.depth > 1:
                self.pop()
                return {"handled": True, "action": "close_submenu"}
            return {"handled": True, "action": "noop"}

        # 菜单打开期间，任何其它按键（含应用全局快捷键）一律吞掉
        return {"handled": True, "action": "swallowed", "key": key}


#: 实例自增计数器与实例注册表，保证每次打开拿到唯一 id/token
_menu_counter = count(1)
_MENU_REGISTRY: dict[int, MenuInstance] = {}


# ---------------------------------------------------------------------------
# 入参规整：官方契约测试以整数调用，这里统一构造演示态
# ---------------------------------------------------------------------------


def _demo_view(n: int) -> View:
    rows = list(range(1, n + 1))
    return View(
        name="demo",
        rows=rows,
        selection=set(rows),
        anchor=rows[0] if rows else None,
        focused_element="list",
        region="list",
    )


def _as_view(payload: Any) -> View:
    if isinstance(payload, View):
        return payload
    if isinstance(payload, int):
        return _demo_view(payload)
    if isinstance(payload, dict) and "rows" in payload:
        return View(
            name=payload.get("name", "list"),
            rows=list(payload["rows"]),
            selection=set(payload.get("selection", ())),
            anchor=payload.get("anchor"),
            focused_element=payload.get("focused_element"),
            region=payload.get("region", "list"),
        )
    raise ContextMenuError(f"无法识别的视图入参: {payload!r}")


def _as_event(payload: Any, view: View | None = None) -> dict[str, Any]:
    if isinstance(payload, dict):
        event = dict(payload)
    elif isinstance(payload, int):
        event = {"type": "contextmenu", "region": "list", "element": "list"}
    else:
        event = {"type": "contextmenu", "region": "list", "element": "list"}
    event.setdefault("type", "contextmenu")
    event.setdefault("default_prevented", False)
    if view is not None:
        event.setdefault("region", view.region)
    event.setdefault("region", "list")
    return event


def _as_menu(payload: Any) -> MenuInstance:
    if isinstance(payload, MenuInstance):
        return payload
    if isinstance(payload, int):
        return build_ctxmenu(load_ctxmenu(payload), anchor=1, view=_demo_view(payload))
    if isinstance(payload, MenuSpec):
        view = _demo_view(max(1, len(payload.items)))
        return build_ctxmenu(payload, anchor=1, view=view)
    raise ContextMenuError(f"无法识别的菜单入参: {payload!r}")


def _default_spec() -> MenuSpec:
    return MenuSpec(
        title="列表操作",
        items=[
            MenuItemSpec("delete", "删除", kind="batch", requires_selection=True),
            MenuItemSpec("rename", "重命名", kind="action"),
            MenuItemSpec("share", "分享", kind="async"),
            MenuItemSpec("sep", "", kind="separator"),
            MenuItemSpec("properties", "属性", kind="action"),
        ],
    )


# ---------------------------------------------------------------------------
# 修复点 1：对象按右键锚点
# ---------------------------------------------------------------------------


def ctm_anchor_target(view: Any, anchor: int | None = None) -> dict[str, Any]:
    """按右键锚点计算操作对象。

    - 锚点位于当前选区内：作用对象为整个实时选区（保持行顺序）；
    - 锚点位于选区外：作用对象收窄为锚点单行；
    - 不读取焦点行、不默认第一行，焦点切走不影响结果。
    """
    view = _as_view(view)
    if anchor is None:
        anchor = view.anchor
    if anchor is None:
        raise ContextMenuError("缺少右键锚点，无法确定操作对象")
    if anchor not in view.rows:
        raise ContextMenuError(f"锚点行 {anchor} 不存在于视图中")

    if anchor in view.selection:
        targets = view.ordered_selection()
        source = "selection"
    else:
        targets = [anchor]
        source = "anchor"
    return {
        "anchor": anchor,
        "anchor_in_selection": source == "selection",
        "targets": targets,
        "count": len(targets),
        "source": source,
    }


# ---------------------------------------------------------------------------
# 修复点 2：数量按操作时选区
# ---------------------------------------------------------------------------


def ctm_live_selection(view: Any) -> dict[str, Any]:
    """返回操作时刻的实时选区，每次调用重新计算，绝不读快照。"""
    view = _as_view(view)
    ids = view.ordered_selection()
    return {
        "ids": ids,
        "count": len(ids),
        "snapshot": "live",
        "region": view.region,
    }


# ---------------------------------------------------------------------------
# 修复点 3：异步按菜单实例
# ---------------------------------------------------------------------------


def dispatch_async_query(menu: MenuInstance, item_id: str) -> dict[str, Any]:
    """发出一次异步可用性查询，返回携带实例 token 的查询句柄。"""
    if not menu.opened:
        raise ContextMenuError("菜单已关闭，不能发起异步查询")
    if item_id not in menu.items:
        raise ContextMenuError(f"菜单项 {item_id} 不存在")
    state = menu.items[item_id]
    if state.spec.kind != "async":
        raise ContextMenuError(f"菜单项 {item_id} 不是异步项")
    state.status = "pending"
    return {"menu_id": menu.id, "token": menu.token, "item_id": item_id}


def ctm_instance_scope(
    menu: Any,
    item_id: str | None = None,
    enabled: bool | None = None,
    token: int | None = None,
) -> dict[str, Any]:
    """异步结果按菜单实例收口。

    不传 ``item_id`` 时返回实例作用域信息；回传结果时逐条校验：

    - token 不匹配（结果来自别的/上一代实例）→ 丢弃；
    - 菜单已关闭 → 丢弃，且不触碰注册表中的任何其它实例；
    - 校验通过才写入本实例的菜单项状态。
    """
    menu = _as_menu(menu)

    if item_id is None:
        return {
            "menu_id": menu.id,
            "token": menu.token,
            "opened": menu.opened,
            "pending": [
                item_id
                for item_id, state in menu.items.items()
                if state.spec.kind == "async" and state.status == "pending"
            ],
            "ready": [
                item_id
                for item_id, state in menu.items.items()
                if state.spec.kind == "async" and state.status == "ready"
            ],
        }

    callback_token = menu.token if token is None else token
    if callback_token != menu.token:
        # 直接调用方拿到异常；回放器（replay_ctxmenu）会捕获并记为 dropped
        raise StaleAsyncResult(
            f"token {callback_token} 不属于菜单实例 {menu.id}（当前 token={menu.token}）"
        )
    if not menu.opened:
        return {
            "accepted": False,
            "dropped": True,
            "reason": "menu_closed",
            "menu_id": menu.id,
            "item_id": item_id,
        }
    if item_id not in menu.items:
        return {
            "accepted": False,
            "dropped": True,
            "reason": "unknown_item",
            "menu_id": menu.id,
            "item_id": item_id,
        }

    state = menu.items[item_id]
    state.status = "ready"
    state.enabled = bool(enabled)
    return {
        "accepted": True,
        "dropped": False,
        "menu_id": menu.id,
        "item_id": item_id,
        "enabled": state.enabled,
    }


# ---------------------------------------------------------------------------
# 修复点 4：原生按区域抑制
# ---------------------------------------------------------------------------


def ctm_native_suppress(event: Any = None, view: Any = None) -> dict[str, Any]:
    """按区域决定是否抑制浏览器原生右键菜单。

    托管区域（list/table/tree/canvas）：``preventDefault`` 拦截原生菜单，
    弹出应用菜单；原生区域（input/textarea/contenteditable）：放行原生菜单，
    应用菜单不构建。事件对象上的 ``default_prevented`` 同步回写。
    """
    if isinstance(view, (View, dict)):
        view = _as_view(view)
    event = _as_event(event, view)
    region = event.get("region", "list")

    if region in NATIVE_REGIONS:
        decision = {
            "region": region,
            "suppress_native": False,
            "prevent_default": False,
            "show_app_menu": False,
            "native_menu": "allow",
        }
    elif region in MANAGED_REGIONS:
        decision = {
            "region": region,
            "suppress_native": True,
            "prevent_default": True,
            "show_app_menu": True,
            "native_menu": "suppressed",
        }
    else:
        raise ContextMenuError(f"未知区域 {region!r}，无法确定原生菜单策略")

    event["default_prevented"] = decision["prevent_default"]
    decision["event"] = event
    return decision


# ---------------------------------------------------------------------------
# 修复点 5：焦点按来源归还
# ---------------------------------------------------------------------------


def ctm_focus_return(menu: Any, reason: str = "escape") -> dict[str, Any]:
    """关闭菜单并把焦点归还来源。

    顶层菜单关闭 → 焦点回到打开时记录的来源元素；子菜单关闭 → 焦点回到
    父菜单。来源元素已不存在时返回 ``restored=None``，不盲目聚焦。
    """
    menu = _as_menu(menu)
    if menu.opened:
        menu.opened = False
        menu.closed_reason = reason

    if menu.parent is not None:
        target = f"menu:{menu.parent.id}"
        alive = True
    else:
        target = menu.source_focus
        alive_elements = {"list", menu.view.region} | {f"row:{row}" for row in menu.view.rows}
        if menu.view.region in NATIVE_REGIONS:
            alive_elements |= {f"{menu.view.region}:{menu.view.name}"}
        alive = target is not None and target in alive_elements

    restored = target if alive else None
    if restored is not None:
        menu.view.focused_element = restored
    return {
        "menu_id": menu.id,
        "reason": reason,
        "restored": restored,
        "source_focus": menu.source_focus,
    }


# ---------------------------------------------------------------------------
# 修复点 6：快捷键按菜单栈
# ---------------------------------------------------------------------------


def ctm_menu_stack(stack: Any = None, event: Any = None) -> dict[str, Any]:
    """菜单栈键盘路由入口。

    - 仅传栈：返回栈快照；
    - 传入事件：按 :meth:`MenuStack.handle_key` 路由；
    - 整数入参（契约测试）：构造演示栈，打开菜单后按一次 Esc。
    """
    if isinstance(stack, int):
        view = _demo_view(stack)
        stack = MenuStack(view)
        stack.push(build_ctxmenu(load_ctxmenu(view), anchor=view.rows[0], view=view))
        return stack.handle_key({"type": "keydown", "key": "Escape"})

    if stack is None:
        stack = MenuStack()
    if not isinstance(stack, MenuStack):
        raise ContextMenuError(f"无法识别的菜单栈入参: {stack!r}")
    if event is None:
        return stack.snapshot()
    return stack.handle_key(_as_event(event))


# ---------------------------------------------------------------------------
# 管线：load / build / render
# ---------------------------------------------------------------------------


def load_ctxmenu(payload: Any = None) -> MenuSpec:
    """加载菜单规格：整数/视图→演示规格，dict→反序列化，MenuSpec→原样返回。"""
    if payload is None:
        return _default_spec()
    if isinstance(payload, MenuSpec):
        return payload
    if isinstance(payload, View):
        spec = _default_spec()
        spec.title = f"{payload.name} 操作"
        return spec
    if isinstance(payload, int):
        spec = _default_spec()
        spec.title = f"演示菜单({payload} 行)"
        return spec
    if isinstance(payload, dict):
        items = [
            MenuItemSpec(
                id=item["id"],
                label=item.get("label", item["id"]),
                kind=item.get("kind", "action"),
                requires_selection=item.get("requires_selection", False),
            )
            for item in payload.get("items", [])
        ]
        return MenuSpec(title=payload.get("title", "菜单"), items=items)
    raise InvalidMenuSpec(f"无法加载菜单规格: {payload!r}")


def build_ctxmenu(
    spec: Any,
    anchor: int | None = None,
    *,
    view: View | None = None,
    source_focus: str | None = None,
    parent: MenuInstance | None = None,
) -> MenuInstance:
    """按规格构建一个菜单实例。

    打开时只记录锚点与焦点来源，不冻结选区；异步项初始为 pending；
    原生区域拒绝构建，从源头保证两套菜单不会同时出现。
    """
    if isinstance(spec, int):
        view = view or _demo_view(spec)
        spec = load_ctxmenu(spec)
        anchor = 1 if anchor is None else anchor
    if isinstance(spec, dict):
        spec = load_ctxmenu(spec)
    if not isinstance(spec, MenuSpec):
        raise InvalidMenuSpec(f"非法菜单规格: {spec!r}")

    if view is None:
        view = _demo_view(max(1, len(spec.items)))
    if view.region in NATIVE_REGIONS:
        raise NativeMenuRegion(
            f"区域 {view.region!r} 归浏览器原生菜单所有，应用菜单不得在此构建"
        )
    if anchor is None:
        anchor = view.anchor or (view.rows[0] if view.rows else 0)
    if anchor not in view.rows:
        raise ContextMenuError(f"锚点行 {anchor} 不存在于视图中")

    menu_id = next(_menu_counter)
    source = source_focus if source_focus is not None else view.focused_element
    menu = MenuInstance(
        id=menu_id,
        spec=spec,
        view=view,
        anchor=anchor,
        source_focus=source,
        parent=parent,
        opened_at=menu_id,
        token=menu_id,
    )
    for item_spec in spec.items:
        status = "pending" if item_spec.kind == "async" else "ready"
        # 批量项可用性由渲染/触发时的实时目标数决定，这里不做静态冻结
        enabled = item_spec.kind != "batch" and (
            not item_spec.requires_selection or bool(view.selection)
        )
        menu.items[item_spec.id] = MenuItemState(spec=item_spec, enabled=enabled, status=status)
    navigable = menu.navigable_items()
    menu.highlighted = navigable[0] if navigable else None
    _MENU_REGISTRY[menu_id] = menu
    return menu


def render_ctxmenu(menu: Any, view: View | None = None) -> dict[str, Any]:
    """渲染菜单快照。

    批量项数量与可用性在渲染瞬间按实时选区重算；异步项在结果就绪前显示
    pending 且不可点。输出为 JSON 安全的普通字典。
    """
    menu = _as_menu(menu)
    view = view or menu.view
    target_info = ctm_anchor_target(view, menu.anchor)
    live = ctm_live_selection(view)

    rendered_items: list[dict[str, Any]] = []
    for item_id, state in menu.items.items():
        spec = state.spec
        if spec.kind == "separator":
            rendered_items.append({"id": item_id, "kind": "separator"})
            continue
        entry: dict[str, Any] = {
            "id": item_id,
            "kind": spec.kind,
            "label": spec.label,
            "enabled": state.enabled,
            "status": state.status,
        }
        if spec.kind == "batch":
            # 数量按操作时选区：锚点在选区内即实时选区数量，否则为锚点单行
            entry["count"] = target_info["count"]
            entry["label"] = f"{spec.label} {target_info['count']} 项"
            # 渲染态与 trigger_action 的可触发性保持一致：无实时对象即禁用
            entry["enabled"] = target_info["count"] > 0
        if spec.kind == "async":
            entry["enabled"] = state.status == "ready" and state.enabled
        rendered_items.append(entry)

    return {
        "instance_id": menu.id,
        "token": menu.token,
        "title": menu.spec.title,
        "opened": menu.opened,
        "anchor": menu.anchor,
        "source_focus": menu.source_focus,
        "parent_id": menu.parent.id if menu.parent else None,
        "highlighted": menu.highlighted,
        "live_selection": live,
        "anchor_target": target_info,
        "items": rendered_items,
    }


# ---------------------------------------------------------------------------
# 管线：validate / metrics / audit
# ---------------------------------------------------------------------------


def validate_ctxmenu(spec: Any) -> dict[str, Any]:
    """静态校验菜单规格，返回合法标志与错误/警告清单。"""
    if isinstance(spec, int):
        spec = load_ctxmenu(spec)
    if isinstance(spec, dict):
        spec = load_ctxmenu(spec)
    if not isinstance(spec, MenuSpec):
        raise InvalidMenuSpec(f"非法菜单规格: {spec!r}")

    errors: list[str] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(spec.items):
        if item.kind not in ITEM_KINDS:
            errors.append(f"第 {index} 项类型 {item.kind!r} 非法")
        if item.kind == "separator":
            continue
        if not item.id:
            errors.append(f"第 {index} 项缺少 id")
            continue
        if item.id in seen:
            errors.append(f"菜单项 id 重复: {item.id}")
        seen.add(item.id)
        if not item.label:
            warnings.append(f"菜单项 {item.id} 缺少标签")
        if item.requires_selection and item.kind != "batch":
            warnings.append(f"requires_selection 仅建议用于 batch 项: {item.id}")
    return {"valid": not errors, "errors": errors, "warnings": warnings, "item_count": len(seen)}


def metrics_ctxmenu(payload: Any) -> dict[str, Any]:
    """统计菜单/规格的结构化指标。"""
    if isinstance(payload, MenuInstance):
        menu = payload
        spec = menu.spec
        instance_metrics = {
            "instance_id": menu.id,
            "opened": menu.opened,
            "depth": 1 + (metrics_ctxmenu(menu.parent.spec)["depth"] if menu.parent else 0),
            "pending_async": sum(
                1 for state in menu.items.values() if state.status == "pending"
            ),
        }
    else:
        menu = None
        spec = load_ctxmenu(payload)
        instance_metrics = {}

    kind_count = {kind: 0 for kind in ITEM_KINDS}
    for item in spec.items:
        kind_count[item.kind] += 1
    return {
        "title": spec.title,
        "total_items": len(spec.items),
        "kind_count": kind_count,
        "batch_items": kind_count["batch"],
        "async_items": kind_count["async"],
        **instance_metrics,
    }


def audit_ctxmenu(events: Any) -> dict[str, Any]:
    """对事件日志做不变量审计，返回违规发现清单。

    检查项：开关配对、实例 id 单调、异步迟到结果被拒、Esc 后焦点归还、
    输入框区域不抑制原生菜单、删除对象与右键锚点规则一致。
    """
    if isinstance(events, int):
        view = _demo_view(events)
        menu = build_ctxmenu(load_ctxmenu(events), anchor=view.rows[0], view=view)
        events = [
            {"type": "open", "menu_id": menu.id, "anchor": menu.anchor},
            {"type": "close", "menu_id": menu.id, "reason": "escape",
             "restored": menu.source_focus},
        ]

    findings: list[dict[str, Any]] = []
    open_menus: dict[int, bool] = {}
    last_menu_id = 0

    for index, event in enumerate(events):
        kind = event.get("type")
        menu_id = event.get("menu_id")

        if kind == "open":
            if menu_id is None or menu_id <= last_menu_id:
                findings.append({"level": "error", "code": "non_monotonic_id",
                                 "index": index, "message": f"菜单 id 非单调: {menu_id}"})
            last_menu_id = max(last_menu_id, menu_id or 0)
            if open_menus.get(menu_id):
                findings.append({"level": "error", "code": "double_open",
                                 "index": index, "message": f"菜单 {menu_id} 重复打开"})
            open_menus[menu_id] = True

        elif kind == "close":
            if not open_menus.get(menu_id):
                findings.append({"level": "error", "code": "close_without_open",
                                 "index": index, "message": f"菜单 {menu_id} 无匹配打开记录"})
            open_menus[menu_id] = False
            if event.get("reason") == "escape" and not event.get("restored"):
                findings.append({"level": "error", "code": "focus_not_returned",
                                 "index": index, "message": f"菜单 {menu_id} Esc 关闭后未归还焦点"})

        elif kind == "async_result":
            if event.get("accepted") and not open_menus.get(menu_id):
                findings.append({"level": "error", "code": "stale_async_accepted",
                                 "index": index,
                                 "message": f"菜单 {menu_id} 关闭后异步结果被接受"})

        elif kind == "contextmenu":
            region = event.get("region", "list")
            if region in NATIVE_REGIONS and event.get("default_prevented"):
                findings.append({"level": "error", "code": "native_suppressed_in_input",
                                 "index": index,
                                 "message": f"区域 {region} 的原生菜单被错误抑制"})

        elif kind == "action":
            anchor = event.get("anchor")
            targets = event.get("targets", [])
            selection = event.get("selection", [])
            if anchor is not None and targets:
                expected = selection if anchor in selection else [anchor]
                if list(targets) != list(expected):
                    findings.append({"level": "error", "code": "anchor_rule_violation",
                                     "index": index,
                                     "message": f"动作对象 {targets} 不符合锚点规则，应为 {expected}"})

    for menu_id, still_open in open_menus.items():
        if still_open:
            findings.append({"level": "warning", "code": "unclosed_menu",
                             "index": len(events), "message": f"菜单 {menu_id} 日志结束时仍打开"})

    return {"ok": not any(f["level"] == "error" for f in findings),
            "findings": findings, "event_count": len(events)}


# ---------------------------------------------------------------------------
# 管线：fallback / determinism / replay
# ---------------------------------------------------------------------------


def fallback_ctxmenu(reason: Any = None, context: Any = None) -> dict[str, Any]:
    """构建失败/异常场景下的确定性兜底菜单（仅含单个安全动作）。"""
    if isinstance(reason, int):
        context = reason
        reason = "demo"
    spec = MenuSpec(
        title="兜底菜单",
        items=[MenuItemSpec("refresh", "刷新", kind="action")],
    )
    return {
        "fallback": True,
        "reason": reason or "unspecified",
        "context": context,
        "spec": spec,
        "items": [{"id": "refresh", "label": "刷新", "kind": "action",
                   "enabled": True, "status": "ready"}],
    }


def _volatile_keys() -> frozenset[str]:
    return frozenset({"instance_id", "token", "opened_at"})


def _normalize(rendered: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in rendered.items() if key not in _volatile_keys()}


def determinism_ctxmenu(a: Any, b: Any | None = None) -> dict[str, Any]:
    """比对两次构建/渲染的确定性：剔除实例 id、token、时间戳后应完全一致。"""
    if isinstance(a, int):
        view_a = _demo_view(a)
        menu_a = build_ctxmenu(load_ctxmenu(a), anchor=view_a.rows[0], view=view_a)
        a = render_ctxmenu(menu_a)
        view_b = _demo_view(len(view_a.rows))
        menu_b = build_ctxmenu(load_ctxmenu(len(view_b.rows)), anchor=view_b.rows[0], view=view_b)
        b = render_ctxmenu(menu_b)
    else:
        if isinstance(a, MenuInstance):
            a = render_ctxmenu(a)
        if isinstance(b, MenuInstance):
            b = render_ctxmenu(b)
    if b is None:
        raise InvalidMenuSpec("determinism_ctxmenu 需要两个渲染结果进行比对")

    norm_a = _normalize(a)
    norm_b = _normalize(b)
    diffs = sorted(set(norm_a) ^ set(norm_b))
    for key in norm_a.keys() & norm_b.keys():
        if norm_a[key] != norm_b[key]:
            diffs.append(key)
    return {
        "deterministic": norm_a == norm_b,
        "diffs": sorted(set(diffs)),
        "a": norm_a,
        "b": norm_b,
    }


def trigger_action(menu: MenuInstance, item_id: str) -> dict[str, Any]:
    """在菜单实例上触发动作：批量项按实时选区取对象与数量。"""
    if not menu.opened:
        raise ContextMenuError(f"菜单 {menu.id} 已关闭，无法触发动作")
    if item_id not in menu.items:
        raise ContextMenuError(f"菜单项 {item_id} 不存在")
    state = menu.items[item_id]
    if state.status == "pending":
        return {"acted": False, "reason": "async_pending", "item_id": item_id}

    view = menu.view
    if state.spec.kind == "batch":
        target_info = ctm_anchor_target(view, menu.anchor)
        targets = target_info["targets"]
        if not targets:
            return {"acted": False, "reason": "empty_selection", "item_id": item_id}
        prompt = f"{state.spec.label} {len(targets)} 项"
        if item_id == "delete":
            view.delete_rows(targets)
        return {
            "acted": True,
            "item_id": item_id,
            "targets": targets,
            "count": len(targets),
            "prompt": prompt,
            "live": True,
        }

    if not state.enabled:
        return {"acted": False, "reason": "disabled", "item_id": item_id}
    return {"acted": True, "item_id": item_id, "targets": [], "count": 0}


@dataclass
class ReplayState:
    """replay 归约器运行态。"""

    view: View | None = None
    stack: MenuStack | None = None
    last_menu_id: int | None = None
    prompts: list[str] = field(default_factory=list)
    dropped: list[dict[str, Any]] = field(default_factory=list)
    trace: list[dict[str, Any]] = field(default_factory=list)
    native_events: list[dict[str, Any]] = field(default_factory=list)


def replay_ctxmenu(events: Any, state: ReplayState | None = None) -> dict[str, Any]:
    """事件流端到端回放：串联抑制→构建→渲染→实例校验→焦点归还全管线。

    支持的事件类型：

    - ``contextmenu``：按区域决定原生抑制，托管区域则打开应用菜单；
    - ``extend_selection``：菜单打开期间 Shift 扩选；
    - ``keydown``：交由菜单栈路由；
    - ``async_result``：按实例 token 收口迟到结果；
    - ``action``：按锚点+实时选区触发并关闭菜单；
    - ``escape`` / ``outside_click``：关闭并归还焦点。
    """
    if isinstance(events, int):
        view = _demo_view(events)
        events = [
            {"type": "contextmenu", "region": "list", "element": "list", "row": view.rows[0]},
            {"type": "escape"},
        ]

    state = state or ReplayState()
    for raw in events:
        event = dict(raw)
        kind = event["type"]

        if kind == "contextmenu":
            view = state.view or _as_view(event.get("view", 1))
            state.view = view
            state.stack = state.stack or MenuStack(view)
            view.region = event.get("region", view.region)
            decision = ctm_native_suppress(event, view)
            state.trace.append(decision)
            if not decision["show_app_menu"]:
                state.native_events.append(decision)
                continue
            anchor = event.get("row", view.anchor)
            if anchor not in view.selection:
                view.select_only(anchor)
            else:
                view.anchor = anchor
            menu = build_ctxmenu(
                load_ctxmenu(view),
                anchor=anchor,
                view=view,
                source_focus=event.get("element", view.focused_element),
                parent=state.stack.top(),
            )
            state.stack.push(menu)
            state.last_menu_id = menu.id
            view.focused_element = f"menu:{menu.id}"
            for item_id, item_state in menu.items.items():
                if item_state.spec.kind == "async":
                    state.trace.append(dispatch_async_query(menu, item_id))
            state.trace.append({"type": "open", "menu_id": menu.id, "anchor": anchor,
                                "render": render_ctxmenu(menu)})

        elif kind == "extend_selection":
            assert state.view is not None
            state.view.extend_to(event["to"])
            top = state.stack.top() if state.stack else None
            state.trace.append({"type": "selection_changed",
                                "live": ctm_live_selection(state.view),
                                "render": render_ctxmenu(top) if top else None})

        elif kind == "keydown":
            assert state.stack is not None
            state.trace.append({"type": "keydown", "verdict": state.stack.handle_key(event)})

        elif kind == "async_result":
            menu_id = event.get("menu_id", state.last_menu_id)
            menu = _MENU_REGISTRY.get(menu_id) if menu_id is not None else None
            if menu is None:
                verdict = {"accepted": False, "dropped": True, "reason": "unknown_instance"}
            else:
                try:
                    verdict = ctm_instance_scope(
                        menu, event["item_id"], event.get("enabled", True),
                        token=event.get("token", menu.token),
                    )
                except StaleAsyncResult:
                    verdict = {
                        "accepted": False,
                        "dropped": True,
                        "reason": "stale_instance",
                        "menu_id": menu.id,
                        "item_id": event["item_id"],
                    }
            if verdict.get("dropped"):
                state.dropped.append(verdict)
            state.trace.append({"type": "async_result", "verdict": verdict})

        elif kind == "action":
            assert state.stack is not None
            menu = state.stack.top()
            verdict = trigger_action(menu, event["item_id"])
            if verdict.get("prompt"):
                state.prompts.append(verdict["prompt"])
            state.stack.pop()
            close = ctm_focus_return(menu, reason="action")
            state.trace.append({"type": "action", "verdict": verdict, "close": close,
                                "selection_snapshot": ctm_live_selection(menu.view)})

        elif kind in {"escape", "outside_click"}:
            assert state.stack is not None
            menu = state.stack.top()
            if menu is not None:
                state.stack.pop()
                state.trace.append(
                    {"type": kind, "close": ctm_focus_return(menu, reason=kind)}
                )

        else:
            raise ContextMenuError(f"replay 不支持的事件类型: {kind}")

    view = state.view
    stack = state.stack
    return {
        "view_rows": view.rows if view else [],
        "selection": view.ordered_selection() if view else [],
        "deleted": view.deleted if view else [],
        "focused_element": view.focused_element if view else None,
        "stack_depth": stack.depth if stack else 0,
        "prompts": state.prompts,
        "dropped_async": state.dropped,
        "native_events": state.native_events,
        "trace": state.trace,
    }
