"""针对用户反馈的六个故障场景的行为测试。

每个测试对应一个真实复现路径，证明修复原则被落实而不只是满足函数存在性契约。
"""

import pytest

import desktop.ctxmenu as mod
from desktop.ctxmenu import (
    MenuStack,
    NativeMenuRegion,
    ReplayState,
    StaleAsyncResult,
    View,
    build_ctxmenu,
    ctm_anchor_target,
    ctm_focus_return,
    ctm_instance_scope,
    ctm_live_selection,
    ctm_menu_stack,
    ctm_native_suppress,
    dispatch_async_query,
    load_ctxmenu,
    render_ctxmenu,
    replay_ctxmenu,
    trigger_action,
)


def make_view(n=5, region="list"):
    rows = list(range(1, n + 1))
    return View(
        name="files",
        rows=rows,
        selection=set(),
        anchor=None,
        focused_element="list",
        region=region,
    )


# ---------------------------------------------------------------------------
# 场景 1：右键第三行 → 焦点切走 → 点删除，作用对象仍是锚点而非第一行
# ---------------------------------------------------------------------------


class TestAnchorTarget:
    def test_right_click_outside_selection_targets_anchor_only(self):
        view = make_view()
        view.select_only(1)  # 当前选中第一行
        # 在第三行上右键：锚点 3 不在选区内
        result = ctm_anchor_target(view, anchor=3)
        assert result["targets"] == [3]
        assert result["source"] == "anchor"

    def test_focus_change_does_not_move_target(self):
        view = make_view()
        view.select_only(1)
        ctm_anchor_target(view, anchor=3)
        # 菜单打开期间焦点被切到第一行
        view.focused_element = "row:1"
        # 点删除时重新按锚点计算，对象仍是第三行
        menu = build_ctxmenu(load_ctxmenu(view), anchor=3, view=view)
        verdict = trigger_action(menu, "delete")
        assert verdict["targets"] == [3]
        assert view.deleted == [3]
        assert 1 in view.rows  # 第一行未被误删

    def test_anchor_inside_selection_applies_to_whole_selection(self):
        view = make_view()
        view.selection = {2, 3, 4}
        view.anchor = 3
        result = ctm_anchor_target(view, anchor=3)
        assert result["targets"] == [2, 3, 4]
        assert result["source"] == "selection"


# ---------------------------------------------------------------------------
# 场景 2：菜单打开期间 Shift 扩选，批量项数量按操作时选区实时计算
# ---------------------------------------------------------------------------


class TestLiveSelection:
    def test_batch_count_reflects_shift_extension(self):
        view = make_view()
        view.select_only(3)
        menu = build_ctxmenu(load_ctxmenu(view), anchor=3, view=view)

        before = render_ctxmenu(menu)
        delete_before = next(item for item in before["items"] if item["id"] == "delete")
        assert delete_before["count"] == 1

        # 打开期间 Shift+下键扩选到第 5 行
        view.extend_to(5)
        assert ctm_live_selection(view)["ids"] == [3, 4, 5]

        after = render_ctxmenu(menu)
        delete_after = next(item for item in after["items"] if item["id"] == "delete")
        assert delete_after["count"] == 3  # 不是打开瞬间冻结的 1

    def test_confirmation_prompt_matches_actual_deleted_rows(self):
        view = make_view()
        view.select_only(3)
        menu = build_ctxmenu(load_ctxmenu(view), anchor=3, view=view)
        view.extend_to(5)  # 扩选成 3 行

        verdict = trigger_action(menu, "delete")
        assert verdict["count"] == 3
        assert verdict["prompt"] == "删除 3 项"
        assert view.deleted == [3, 4, 5]
        assert view.rows == [1, 2]

    def test_live_selection_is_recomputed_each_call(self):
        view = make_view()
        view.select_only(2)
        first = ctm_live_selection(view)
        view.extend_to(4)
        second = ctm_live_selection(view)
        assert first["ids"] == [2]
        assert second["ids"] == [2, 3, 4]

    def test_anchor_outside_empty_selection_renders_single_row_batch(self):
        # 选区为空但锚点有效：批量项收窄为锚点单行，保持可点
        view = make_view()
        view.anchor = 4
        menu = build_ctxmenu(load_ctxmenu(view), anchor=4, view=view)
        rendered = render_ctxmenu(menu)
        delete_item = next(i for i in rendered["items"] if i["id"] == "delete")
        assert delete_item["count"] == 1
        assert delete_item["enabled"] is True
        assert trigger_action(menu, "delete")["targets"] == [4]


# ---------------------------------------------------------------------------
# 场景 3：异步可用性结果迟到（菜单已关/新菜单已开），按实例隔离丢弃
# ---------------------------------------------------------------------------


class TestInstanceScope:
    def test_async_result_after_close_is_dropped(self):
        view = make_view()
        view.select_only(1)
        menu = build_ctxmenu(load_ctxmenu(view), anchor=1, view=view)
        dispatch_async_query(menu, "share")
        ctm_focus_return(menu, reason="escape")  # 菜单关闭

        verdict = ctm_instance_scope(menu, "share", enabled=True)
        assert verdict["dropped"] is True
        assert verdict["reason"] == "menu_closed"

    def test_late_result_does_not_poison_next_menu(self):
        view = make_view()
        view.select_only(1)
        first = build_ctxmenu(load_ctxmenu(view), anchor=1, view=view)
        dispatch_async_query(first, "share")
        ctm_focus_return(first, reason="escape")

        # 第二次打开：全新实例，初始 pending，不继承任何迟到状态
        second = build_ctxmenu(load_ctxmenu(view), anchor=1, view=view)
        assert second.id != first.id
        assert second.token != first.token
        share_state = second.items["share"]
        assert share_state.status == "pending"
        assert render_ctxmenu(second)["instance_id"] == second.id

        # 旧实例的迟到结果即使被错误投递给新 token 也会被拒（抛异常）
        with pytest.raises(StaleAsyncResult):
            ctm_instance_scope(second, "share", enabled=True, token=first.token)
        assert second.items["share"].status == "pending"

        # 属于新实例的正常结果被接受
        ok = ctm_instance_scope(second, "share", enabled=True, token=second.token)
        assert ok["accepted"] is True
        assert second.items["share"].enabled is True


# ---------------------------------------------------------------------------
# 场景 4：输入框右键只出原生菜单，列表右键只出应用菜单（区域抑制）
# ---------------------------------------------------------------------------


class TestNativeSuppress:
    def test_input_region_allows_native_and_blocks_app_menu(self):
        view = make_view(region="input")
        decision = ctm_native_suppress({"type": "contextmenu", "region": "input"}, view)
        assert decision["suppress_native"] is False
        assert decision["show_app_menu"] is False
        assert decision["prevent_default"] is False

        with pytest.raises(NativeMenuRegion):
            build_ctxmenu(load_ctxmenu(view), anchor=1, view=view)

    def test_list_region_suppresses_native_and_shows_app_menu(self):
        view = make_view(region="list")
        decision = ctm_native_suppress({"type": "contextmenu", "region": "list"}, view)
        assert decision["suppress_native"] is True
        assert decision["show_app_menu"] is True
        assert decision["event"]["default_prevented"] is True

        menu = build_ctxmenu(load_ctxmenu(view), anchor=2, view=view)
        assert menu.opened is True


# ---------------------------------------------------------------------------
# 场景 5：Esc 关闭后焦点归还来源，列表键盘上下键恢复
# ---------------------------------------------------------------------------


class TestFocusReturn:
    def test_escape_returns_focus_to_source_list(self):
        view = make_view()
        view.select_only(3)
        view.focused_element = "row:3"
        stack = MenuStack(view)
        menu = build_ctxmenu(load_ctxmenu(view), anchor=3, view=view,
                             source_focus="row:3")
        stack.push(menu)
        view.focused_element = f"menu:{menu.id}"

        verdict = stack.handle_key({"type": "keydown", "key": "Escape"})
        assert verdict["restored"] == "row:3"
        assert view.focused_element == "row:3"
        assert stack.is_empty()

        # 栈空后方向键落回列表
        fallthrough = stack.handle_key({"type": "keydown", "key": "ArrowDown"})
        assert fallthrough["handled"] is False
        assert fallthrough["action"] == "fallthrough"

    def test_submenu_close_returns_focus_to_parent_menu(self):
        view = make_view()
        view.select_only(1)
        parent = build_ctxmenu(load_ctxmenu(view), anchor=1, view=view,
                               source_focus="list")
        child = build_ctxmenu(load_ctxmenu(view), anchor=1, view=view, parent=parent,
                              source_focus=f"menu:{parent.id}")
        result = ctm_focus_return(child, reason="escape")
        assert result["restored"] == f"menu:{parent.id}"
        top_result = ctm_focus_return(parent, reason="escape")
        assert top_result["restored"] == "list"


# ---------------------------------------------------------------------------
# 场景 6：菜单打开期间快捷键按菜单栈路由，不穿透到全局/列表
# ---------------------------------------------------------------------------


class TestMenuStack:
    def test_shortcuts_are_swallowed_while_menu_open(self):
        view = make_view()
        view.select_only(2)
        stack = MenuStack(view)
        stack.push(build_ctxmenu(load_ctxmenu(view), anchor=2, view=view))

        for key in ("Delete", "F2", "a", "Tab"):
            verdict = stack.handle_key({"type": "keydown", "key": key})
            assert verdict["handled"] is True
            assert verdict["action"] == "swallowed"

    def test_arrow_keys_navigate_menu_not_list(self):
        view = make_view()
        view.select_only(1)
        stack = MenuStack(view)
        menu = build_ctxmenu(load_ctxmenu(view), anchor=1, view=view)
        stack.push(menu)

        first = menu.highlighted
        verdict = stack.handle_key({"type": "keydown", "key": "ArrowDown"})
        assert verdict["handled"] is True
        assert verdict["action"] == "navigate"
        assert verdict["highlighted"] != first

    def test_shift_arrows_extend_selection_through_stack(self):
        view = make_view()
        view.select_only(3)
        stack = MenuStack(view)
        stack.push(build_ctxmenu(load_ctxmenu(view), anchor=3, view=view))

        verdict = stack.handle_key(
            {"type": "keydown", "key": "ArrowDown", "shift": True}
        )
        assert verdict["action"] == "extend_selection"
        assert view.ordered_selection() == [3, 4]

    def test_enter_triggers_highlighted_action_and_closes(self):
        view = make_view()
        view.select_only(2)
        stack = MenuStack(view)
        stack.push(build_ctxmenu(load_ctxmenu(view), anchor=2, view=view))
        menu = stack.top()
        menu.highlighted = "delete"

        verdict = stack.handle_key({"type": "keydown", "key": "Enter"})
        assert verdict["acted"] is True
        assert stack.is_empty()
        assert view.focused_element == "list"


# ---------------------------------------------------------------------------
# 端到端回放：六个故障在同一条事件流里都不复发
# ---------------------------------------------------------------------------


class TestReplay:
    def test_full_flow_anchor_live_instance_focus(self):
        view = make_view()
        events = [
            {"type": "contextmenu", "region": "list", "element": "row:3", "row": 3},
            # 菜单打开中 Shift 扩选
            {"type": "extend_selection", "to": 5},
            # 异步查询发出后，迟到结果在关闭后到达
            {"type": "escape"},
            {"type": "async_result", "item_id": "share", "enabled": True},
        ]
        state = ReplayState(view=view, stack=MenuStack(view))
        result = replay_ctxmenu(events, state)

        assert result["stack_depth"] == 0
        assert result["focused_element"] == "row:3"          # 焦点归还
        assert len(result["dropped_async"]) == 1             # 迟到异步被丢
        assert result["dropped_async"][0]["reason"] == "menu_closed"

        # 扩选在渲染快照中被实时反映
        open_trace = next(t for t in result["trace"] if t.get("type") == "selection_changed")
        assert open_trace["live"]["ids"] == [3, 4, 5]
        delete_item = next(i for i in open_trace["render"]["items"] if i["id"] == "delete")
        assert delete_item["count"] == 3

    def test_input_contextmenu_never_opens_app_menu(self):
        view = make_view(region="input")
        result = replay_ctxmenu(
            [{"type": "contextmenu", "region": "input", "element": "input:q"}],
            ReplayState(view=view, stack=MenuStack(view)),
        )
        assert result["stack_depth"] == 0
        assert len(result["native_events"]) == 1
        assert result["native_events"][0]["native_menu"] == "allow"

    def test_replay_demo_int_contract(self):
        result = replay_ctxmenu(3)
        assert result["stack_depth"] == 0
        assert result["focused_element"] == "list"


def test_pipeline_helpers_smoke():
    spec = load_ctxmenu(4)
    validation = mod.validate_ctxmenu(spec)
    assert validation["valid"] is True
    metrics = mod.metrics_ctxmenu(spec)
    assert metrics["total_items"] == len(spec.items)
    assert metrics["async_items"] == 1

    view = make_view()
    view.select_only(1)
    menu_a = build_ctxmenu(spec, anchor=1, view=view)
    menu_b = build_ctxmenu(spec, anchor=1, view=view)
    det = mod.determinism_ctxmenu(menu_a, menu_b)
    assert det["deterministic"] is True

    audit = mod.audit_ctxmenu([
        {"type": "open", "menu_id": 1, "anchor": 1},
        {"type": "close", "menu_id": 1, "reason": "escape", "restored": "list"},
    ])
    assert audit["ok"] is True

    fb = mod.fallback_ctxmenu("build_failed")
    assert fb["fallback"] is True and fb["items"][0]["id"] == "refresh"
