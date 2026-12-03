# pairwise-context-menu-selection

## 领域

应用开发

## 主题

右键菜单与选区上下文

## 说明

对象按右键锚点、数量按操作时选区、异步按菜单实例、原生按区域抑制、焦点按来源归还、快捷键按菜单栈。

## 目录

- `desktop/__init__.py`
- `desktop/ctxmenu.py`：右键菜单领域模块（15 个入口函数 + 领域模型）
- `tests/test_ctxmenu.py`：15 个参数化契约用例
- `tests/test_behavior.py`：六个故障场景的行为回归用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

## 修复原则与入口对照

| 故障现象 | 修复原则 | 入口函数 |
| --- | --- | --- |
| 焦点切走后删除作用到第一行 | 对象按右键锚点：锚点在选区内作用整个选区，否则只作用锚点单行，不读焦点行 | `ctm_anchor_target` / `trigger_action` |
| Shift 扩选后批量数量/提示与实际不符 | 数量按操作时选区：渲染与触发瞬间实时重算，不冻结打开快照 | `ctm_live_selection` / `render_ctxmenu` |
| 异步可用性结果写到下一次菜单 | 异步按菜单实例：每实例唯一 token，关闭后或 token 不符的迟到结果一律丢弃 | `ctm_instance_scope` / `dispatch_async_query` |
| 输入框两套菜单抢焦点 | 原生按区域抑制：输入区放行浏览器菜单且禁止构建应用菜单，托管区拦截原生菜单 | `ctm_native_suppress` / `build_ctxmenu` |
| Esc 后焦点丢失、上下键失效 | 焦点按来源归还：顶层菜单还给来源元素，子菜单还给父菜单 | `ctm_focus_return` |
| 菜单打开时快捷键穿透 | 快捷键按菜单栈：栈内按键统一路由，Esc 逐层关闭，栈空才落回列表 | `ctm_menu_stack` / `MenuStack` |

## 管线函数

`load_ctxmenu`（加载规格）→ `build_ctxmenu`（构建实例）→ `render_ctxmenu`（实时渲染）；
`validate_ctxmenu`（规格校验）、`metrics_ctxmenu`（指标统计）、`audit_ctxmenu`（事件审计）、
`fallback_ctxmenu`（兜底菜单）、`determinism_ctxmenu`（确定性比对）、
`replay_ctxmenu`（事件流端到端回放）。
