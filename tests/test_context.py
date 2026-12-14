import sys
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import rp_core as core
import runtime_config


def test_lore_once_with_disclosure(monkeypatch, tmp_path):
    lore = Mock(return_value='示例公开条目')
    monkeypatch.setattr(core.lore_rag, 'block', lore)
    monkeypatch.setattr(core.lore_rag, 'disclosure_block', lambda *a, **kw: '')
    monkeypatch.setattr(core.self_state, 'block', lambda *a, **kw: '')
    monkeypatch.setattr(runtime_config, 'get', lambda key, default=None:
                        True if key == 'disclosure_policy_enabled' else default)
    with core.mem.state_scope(str(tmp_path)):
        text = core.build_system('今天怎么样', card_text='示例', identity='', redact=False,
                                 include_daily=False, include_rag=False)
    assert text.count('示例公开条目') == 1
    lore.assert_called_once()
    assert lore.call_args.kwargs['disclosure'] is True


def test_history_window():
    turns = [{'text': str(i)} for i in range(20000)]
    msgs = core.build_messages('角色', turns=turns, message='现在呢', private=True)
    assert [m['content'] for m in msgs[1:-1]] == [str(i) for i in range(19976, 20000)]
