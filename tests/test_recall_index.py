import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import embedding
import memory_card
import memory_retrieval as mr
import recall_index as index
import runtime_config


@pytest.fixture
def example(tmp_path, monkeypatch):
    ep = {'id': 1, 'user_said': '花园里的向日葵已经开花了；我准备周末再去看看'}
    query = '之前在花园里看到的那种黄色花朵叫什么名字'
    target = ep['user_said'].split('；')[0]
    def vector(text):
        return [.8, .6] if text == target else [0., 1.]
    monkeypatch.setattr(embedding, 'embed', vector)
    monkeypatch.setattr(mr.mu, 'embed', lambda text: [1., 0.] if text == query else vector(text))
    monkeypatch.setattr(runtime_config, 'get', lambda key, default=None: key == 'recall_segment_max')
    with memory_card.state_scope(str(tmp_path)):
        assert index.build(tmp_path, [ep]) == 2
        yield {'episodes': [ep]}, query


def test_opt_in(example, monkeypatch):
    data, query = example
    assert mr.retrieve(data, query) == data['episodes']
    monkeypatch.setattr(runtime_config, 'get', lambda *args: False)
    assert not mr.retrieve(data, query)


def test_isolation(example, tmp_path, monkeypatch):
    data, query = example
    with memory_card.state_scope(str(tmp_path / 'other')):
        assert not mr.retrieve(data, query)
    monkeypatch.setattr(embedding, 'active_model', lambda: 'different-model')
    assert not mr.retrieve(data, query)


def test_stale_and_corrupt(example, tmp_path):
    data, query = example
    data['episodes'][0]['recap'] = '修改后的事件内容已经发生变化'
    assert not mr.retrieve(data, query)
    del data['episodes'][0]['recap']
    (tmp_path / index.FILE).write_bytes(b'invalid')
    assert not mr.retrieve(data, query)


def test_failure_keeps_index(example, tmp_path, monkeypatch):
    data, query = example
    monkeypatch.setattr(embedding, 'embed', lambda text: None)
    with pytest.raises(RuntimeError):
        index.build(tmp_path, data['episodes'])
    assert mr.retrieve(data, query)


def test_eligibility(example):
    data, query = example
    ep = data['episodes'][0]
    for change in ({'inactive': True}, {'source': 'reading'},
                   {'tags': [next(iter(mr.mu.RELATION_EPISODE_TAGS))]}):
        assert not mr.retrieve({'episodes': [dict(ep, **change)]}, query)
    data['episodes'].append({'id': 2})
    data['supersedes'] = [{'old': 1, 'new': 2}]
    assert not mr.retrieve(data, query)


def test_short_query_and_echo(example, tmp_path, monkeypatch):
    data, _ = example
    monkeypatch.setattr(mr.mu, 'embed', lambda text: [1., 0.] if text == '花园' else [0., 1.])
    assert not mr.retrieve(data, '花园')
    assert index.scores(tmp_path, data['episodes'], [.8, .6])[1] < .97


def test_cli(tmp_path, monkeypatch):
    import json
    import persona
    monkeypatch.setattr(persona, 'state_root', lambda pid: tmp_path)
    monkeypatch.setattr(sys, 'argv', ['recall_index.py', 'build'])
    monkeypatch.setattr(embedding, 'embed', lambda text: [1., 0.])
    for directory in (tmp_path, tmp_path / 'users' / 'example'):
        directory.mkdir(parents=True, exist_ok=True)
        card = {'episodes': [{'id': 1, 'character_said': '明天一起去花园散步吧'}]}
        (directory / 'memory_card.json').write_text(json.dumps(card), encoding='utf-8')
    index.main()
    assert (tmp_path / index.FILE).is_file()
    assert (tmp_path / 'users' / 'example' / index.FILE).is_file()
