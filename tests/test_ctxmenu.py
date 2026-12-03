import pytest
import desktop.ctxmenu as mod

CASES = [
    ("ctm_anchor_target", (1,)),
    ("ctm_live_selection", (1,)),
    ("ctm_instance_scope", (1,)),
    ("ctm_native_suppress", (1,)),
    ("ctm_focus_return", (1,)),
    ("ctm_menu_stack", (1,)),
    ("load_ctxmenu", (1,)),
    ("build_ctxmenu", (1,)),
    ("render_ctxmenu", (1,)),
    ("validate_ctxmenu", (1,)),
    ("metrics_ctxmenu", (1,)),
    ("audit_ctxmenu", (1,)),
    ("fallback_ctxmenu", (1,)),
    ("determinism_ctxmenu", (1,)),
    ("replay_ctxmenu", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
