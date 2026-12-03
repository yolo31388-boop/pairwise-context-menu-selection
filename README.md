# pairwise-context-menu-selection

## 领域

应用开发

## 主题

右键菜单与选区上下文

## 说明

对象按右键锚点、数量按操作时选区、焦点按来源归还。

## 目录

- `desktop/__init__.py`
- `desktop/ctxmenu.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_ctxmenu.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
