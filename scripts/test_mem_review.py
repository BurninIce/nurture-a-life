# -*- coding: utf-8 -*-
"""每日事件二次总结回归测试（memory_review）。

跑法：
    .venv/Scripts/python.exe scripts/test_mem_review.py        # 只打印失败与总计
    .venv/Scripts/python.exe scripts/test_mem_review.py -v     # 逐条打印

全部离线：临时目录里的记忆文件 + 替身模型，不碰真实 state/。
"""
import argparse
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import persona                  # noqa: E402
persona.active_id = lambda: persona.DEFAULT_ID

import memory_card as mem       # noqa: E402
import memory_detail            # noqa: E402
import memory_review            # noqa: E402
import rp_config as cfg         # noqa: E402

VERBOSE = False
RESULTS = []
TEMP_DIRS = []


def check(name, ok, detail=''):
    RESULTS.append((name, bool(ok), detail))
    if VERBOSE or not ok:
        print('%s %s%s' % ('[PASS]' if ok else '[FAIL]', name,
                           ('  → ' + str(detail)[:180]) if detail else ''))
    return ok


def _ep(i, start, end, text, **kw):
    ep = {'id': i, 'start_time': start, 'time': end, 'summary': text,
          'user_said': text, 'character_said': '嗯，' + text[:8],
          'channel': 'private', 'speaker': '霜燃', 'importance': 2,
          'tags': [], 'inactive': False, 'card_eligible': True, 'turn_count': 2}
    ep.update(kw)
    return ep


def _write_detail(tmp, ep, turns):
    span = [{'time': t, 'speaker': '霜燃', 'user': u, 'reply': r}
            for t, u, r in turns]
    detail = memory_detail.build(span, ep, channel=ep.get('channel') or 'private')
    memory_detail.write(tmp, detail)


def _setup(eps, *, last=None, details=True):
    tmp = tempfile.mkdtemp(prefix='mem_review_')
    TEMP_DIRS.append(tmp)
    with mem.state_scope(tmp):
        data = mem._empty()
        data['episodes'] = [dict(e) for e in eps]
        data['last_induct_episode_id'] = (max(e['id'] for e in eps)
                                          if last is None else last)
        mem.save(data)
        if details:
            for ep in eps:
                _write_detail(tmp, ep, [(ep['start_time'], ep['summary'],
                                         ep['character_said'])])
    return tmp


def _load(tmp):
    with mem.state_scope(tmp):
        return mem.load()


def _llm(obj):
    return lambda prompt: json.dumps(obj, ensure_ascii=False)


def _review(tmp, obj, day='2026-10-01'):
    return memory_review.review_scope(tmp, day, call_llm=_llm(obj))


def test_merge():
    tmp = _setup([
        _ep(1, '2026-10-01 20:00', '2026-10-01 20:30', '一起准备晚餐'),
        _ep(2, '2026-10-01 20:40', '2026-10-01 21:10', '一起把晚餐吃完',
            tags=['亲密']),
    ])
    with mem.state_scope(tmp):
        data = mem.load()
        data['card']['impressions'] = [{'text': '和他一起做了晚饭',
                                        'importance': 2, 'src': [1, 2],
                                        'time': '2026-10-01 20:30'}]
        data['commitments'] = [{'text': '下次还一起做饭', 'date': '2026-10-03',
                                'source_episode_ids': [1]}]
        mem.save(data)
    long_summary = ('一起做了晚饭并吃完，' * 12) + '他说以后想一直这样。'
    tags = ['日常', '亲密', '晚饭', '一起生活', '关系推进', '约定', '厨房',
            '长期陪伴', '身份变化', '男朋友', '同居', '关键对话']
    obj = {'groups': [{'ids': [1, 2], 'summary': long_summary,
                       'scene': '家里', 'emotion': '亲密', 'importance': 2,
                       'tags': tags}], 'drop': []}
    rep = _review(tmp, obj)
    data = _load(tmp)
    eps = [e for e in data['episodes'] if not e.get('inactive')]
    check('合并后事件库只剩一条', len(eps) == 1 and eps[0].get('id') == 3, eps)
    merged = eps[0] if eps else {}
    check('合并简述保留较长的重要内容', merged.get('summary') == long_summary
          and len(merged.get('summary') or '') > 80,
          len(merged.get('summary') or ''))
    check('合并事件的标签上限放开到 20 以上',
          len(merged.get('tags') or []) == len(tags), merged.get('tags'))
    check('合并时间覆盖整组',
          merged.get('start_time') == '2026-10-01 20:00'
          and merged.get('time') == '2026-10-01 21:10', merged)
    check('合并保留亲密标签', '亲密' in (merged.get('tags') or []), merged.get('tags'))
    check('已归纳碎片合并后不再作为新事件',
          merged.get('review_settled') is True, merged.get('review_settled'))
    check('卡片来源改指向合并事件',
          (data['card']['impressions'][0].get('src') or []) == [3],
          data['card']['impressions'])
    check('约定来源改指向合并事件',
          (data['commitments'][0].get('source_episode_ids') or []) == [3],
          data['commitments'])
    check('原事件进入删除归档',
          len(data.get('deletions') or []) == 1
          and len((data['deletions'][0].get('episodes') or [])) == 2,
          data.get('deletions'))
    detail = memory_detail.read(tmp, 3)
    check('合并详情保留逐轮原文',
          len(detail.get('turns') or []) == 2 and detail.get('turn_count') == 2,
          detail.get('turns'))
    check('合并详情标签同样不截到 8 个',
          len(detail.get('tags') or []) == len(tags), detail.get('tags'))
    check('详情文件写出后标记版本', merged.get('detail_version') == 1,
          merged.get('detail_version'))
    check('报告记录合并映射', rep.get('groups') and
          rep['groups'][0].get('new_id') == 3, rep)


def test_channel_and_adjacency():
    tmp = _setup([
        _ep(1, '2026-10-01 20:00', '2026-10-01 20:10', '私聊里说的第一段'),
        _ep(2, '2026-10-01 20:11', '2026-10-01 20:20', '群里说的第二段',
            channel='group'),
        _ep(3, '2026-10-01 20:21', '2026-10-01 20:30', '私聊最后一段'),
    ])
    obj = {'groups': [{'ids': [1, 2], 'summary': '错误合并',
                       'importance': 2, 'tags': []}], 'drop': []}
    rep = _review(tmp, obj)
    data = _load(tmp)
    check('跨渠道的事件不会被合并', not rep.get('groups')
          and len(data['episodes']) == 3, rep)

    tmp = _setup([
        _ep(1, '2026-10-01 20:00', '2026-10-01 20:10', '第一段'),
        _ep(2, '2026-10-01 20:11', '2026-10-01 20:20', '中间夹了别的事'),
        _ep(3, '2026-10-01 20:21', '2026-10-01 20:30', '第三段'),
    ])
    obj = {'groups': [{'ids': [1, 3], 'summary': '跨过中间事件合并',
                       'importance': 2, 'tags': []}], 'drop': []}
    rep = _review(tmp, obj)
    data = _load(tmp)
    check('同渠道里跳过中间事件也不会合并', not rep.get('groups')
          and len(data['episodes']) == 3, rep)


def test_cleanup_guards():
    tmp = _setup([
        _ep(1, '2026-10-01 09:00', '2026-10-01 09:01', '嗯', importance=1,
            turn_count=1),
        _ep(2, '2026-10-01 10:00', '2026-10-01 10:10', '有信息量的事',
            importance=2),
        _ep(3, '2026-10-01 11:00', '2026-10-01 11:01', '收藏的短句',
            importance=1, favorite=True, turn_count=1),
        _ep(4, '2026-10-01 12:00', '2026-10-01 12:01', '约定里的短句',
            importance=1, turn_count=1),
        _ep(5, '2026-10-01 13:00', '2026-10-01 13:01', '卡片引用的短句',
            importance=1, turn_count=1),
    ])
    with mem.state_scope(tmp):
        data = mem.load()
        data['commitments'] = [{'text': '约定', 'date': '2026-10-05',
                                'source_episode_ids': [4]}]
        data['card']['facts'] = [{'text': '被引用的事', 'importance': 2,
                                  'src': [5], 'time': '2026-10-01 13:01'}]
        mem.save(data)
    obj = {'groups': [], 'drop': [
        {'id': 1, 'reason': '纯应和'},
        {'id': 2, 'reason': '其实有内容'},
        {'id': 3, 'reason': '收藏'},
        {'id': 4, 'reason': '约定来源'},
        {'id': 5, 'reason': '卡片来源'},
    ]}
    rep = _review(tmp, obj)
    data = _load(tmp)
    alive = {e['id'] for e in data['episodes'] if not e.get('inactive')}
    check('只清理真正无信息量的短事件', rep.get('drops') and
          [x['id'] for x in rep['drops']] == [1], rep.get('drops'))
    check('收藏/约定/卡片来源与有内容事件全部保留',
          alive == {2, 3, 4, 5}, alive)
    check('清理也写入删除归档',
          any((r.get('kind') == 'memory_review_cleanup')
              for r in data.get('deletions') or []), data.get('deletions'))


def test_favorite_and_review_marker():
    tmp = _setup([
        _ep(1, '2026-10-01 20:00', '2026-10-01 20:10', '第一段'),
        _ep(2, '2026-10-01 20:20', '2026-10-01 20:30', '第二段',
            favorite=True),
        _ep(3, '2026-10-01 21:00', '2026-10-01 21:10', '单独的一件事'),
    ])
    obj = {'groups': [{'ids': [1, 2], 'summary': '连续发生的同一件事',
                       'importance': 2, 'tags': ['日常']}], 'drop': []}
    rep = _review(tmp, obj)
    data = _load(tmp)
    by_id = {e['id']: e for e in data['episodes']}
    merged = by_id.get(4) or {}
    single = by_id.get(3) or {}
    check('收藏碎片也能参与合并，收藏转到合并事件',
          merged.get('favorite') is True and 1 not in by_id and 2 not in by_id,
          {'merged': merged.get('favorite'), 'ids': sorted(by_id)})
    check('未合并且未清理的事件也标记为已二次总结',
          single.get('review_day') == '2026-10-01', single)
    check('合并事件自带二次总结日期',
          merged.get('review_day') == '2026-10-01', merged.get('review_day'))


def test_favorite_follows_about():
    tmp = _setup([
        _ep(1, '2026-10-01 20:00', '2026-10-01 20:10', '群里聊到士道的收藏',
            channel='group', about='士道', about_uid='u-shido',
            about_tag='爱照顾人', favorite=True),
        _ep(2, '2026-10-01 20:20', '2026-10-01 20:30', '继续聊士道',
            channel='group', about='士道', about_uid='u-shido',
            about_tag='爱照顾人'),
    ])
    obj = {'groups': [{'ids': [1, 2], 'summary': '群里聊士道',
                       'importance': 2, 'tags': []}], 'drop': []}
    _review(tmp, obj)
    ep = _load(tmp)['episodes'][0]
    check('同一归属的收藏转到合并事件',
          ep.get('favorite') is True and ep.get('about_uid') == 'u-shido',
          ep)

    tmp = _setup([
        _ep(1, '2026-10-01 20:00', '2026-10-01 20:10', '收藏的一段',
            channel='group', about='士道', about_uid='u-shido',
            favorite=True),
        _ep(2, '2026-10-01 20:20', '2026-10-01 20:30', '另一段',
            channel='group', about='折纸', about_uid='u-origami'),
    ])
    obj = {'groups': [{'ids': [1, 2], 'summary': '两段不同群友的对话',
                       'importance': 2, 'tags': []}], 'drop': []}
    _review(tmp, obj)
    ep = _load(tmp)['episodes'][0]
    check('归属不一致的组不继承收藏，也不保留单一归属',
          ep.get('favorite') is False and not ep.get('about_uid')
          and not ep.get('about'), ep)

    tmp = _setup([
        _ep(1, '2026-10-01 20:00', '2026-10-01 20:10', '私聊里的收藏',
            favorite=True),
        _ep(2, '2026-10-01 20:20', '2026-10-01 20:30', '私聊里的后段'),
    ])
    obj = {'groups': [{'ids': [1, 2], 'summary': '私聊里的同一件事',
                       'importance': 2, 'tags': []}], 'drop': []}
    _review(tmp, obj)
    ep = _load(tmp)['episodes'][0]
    check('没有群友归属的收藏仍随合并保留',
          ep.get('favorite') is True and ep.get('about_uid') == '', ep)


def test_history_backfill():
    tmp = _setup([
        _ep(1, '2026-09-29 20:00', '2026-09-29 20:10', '第一天前段'),
        _ep(2, '2026-09-29 20:20', '2026-09-29 20:30', '第一天后段',
            favorite=True),
        _ep(3, '2026-09-30 21:00', '2026-09-30 21:10', '第二天的事'),
        _ep(4, '2026-10-01 22:00', '2026-10-01 22:10', '第三天的事'),
    ])
    data = _load(tmp)
    check('补跑日期按未整理事件枚举',
          memory_review.pending_days(data, '2026-10-01')
          == ['2026-09-29', '2026-09-30', '2026-10-01'],
          memory_review.pending_days(data, '2026-10-01'))

    def llm(prompt):
        if '第一天前段' in prompt:
            return json.dumps({'groups': [{
                'ids': [1, 2], 'summary': '第一天连续发生的同一件事',
                'importance': 2, 'tags': []}], 'drop': []}, ensure_ascii=False)
        return json.dumps({'groups': [], 'drop': []}, ensure_ascii=False)

    rep = memory_review.review_history_scope(tmp, '2026-10-01', call_llm=llm)
    data = _load(tmp)
    alive = [e for e in data['episodes'] if not e.get('inactive')]
    check('历史补跑处理所有未整理日期',
          rep.get('days') == ['2026-09-29', '2026-09-30', '2026-10-01']
          and all(e.get('review_day') for e in alive), alive)
    check('补跑后不再有未整理日期',
          memory_review.pending_days(data, '2026-10-01') == [],
          memory_review.pending_days(data, '2026-10-01'))
    check('补跑合并同样按归属转移收藏',
          any(e.get('favorite') is True and e.get('summary') ==
              '第一天连续发生的同一件事' for e in alive), alive)


def test_superseded_intimate_is_reviewed():
    tmp = _setup([
        _ep(1, '2026-10-01 20:00', '2026-10-01 20:30',
            '浴室里的一场亲密性爱', tags=['亲密'], turn_count=4),
        _ep(2, '2026-10-01 20:40', '2026-10-01 21:00', '余韵里许下承诺'),
        _ep(3, '2026-10-02 10:00', '2026-10-02 10:10', '普通的旧事实'),
        _ep(4, '2026-10-02 10:20', '2026-10-02 10:30', '更新后的普通事实'),
    ])
    with mem.state_scope(tmp):
        data = mem.load()
        data['supersedes'] = [
            {'new': 2, 'old': 1, 'at': '2026-10-01 21:00'},
            {'new': 4, 'old': 3, 'at': '2026-10-02 10:30'},
        ]
        for e in data['episodes']:
            if e['id'] in (2, 4):
                e['review_day'] = e['start_time'][:10]
        mem.save(data)

    data = _load(tmp)
    start, end = memory_review._window('2026-10-01')
    check('候选包含被取代的亲密事件',
          [e['id'] for e in memory_review._candidates(data, start, end)] == [1],
          memory_review._candidates(data, start, end))
    check('被取代的亲密事件仍计入待整理日期',
          memory_review.pending_days(data, '2026-10-02') == ['2026-10-01'],
          memory_review.pending_days(data, '2026-10-02'))

    memory_review.review_scope(tmp, '2026-10-01')
    memory_review.review_scope(tmp, '2026-10-02')
    data = _load(tmp)
    by_id = {e['id']: e for e in data['episodes']}
    check('被取代的亲密事件会进入二次总结',
          by_id[1].get('review_day') == '2026-10-01', by_id[1])
    check('被取代的普通旧事实仍跳过整理',
          not by_id[3].get('review_day'), by_id[3])


def test_daily_init_catches_up_missed_days():
    import datetime
    root = tempfile.mkdtemp(prefix='mem_review_root_')
    TEMP_DIRS.append(root)
    udir = os.path.join(root, 'users', '10001')
    os.makedirs(udir)
    eps = [
        _ep(1, '2026-09-29 20:00', '2026-09-29 20:10', '停服前的一天'),
        _ep(2, '2026-09-30 21:00', '2026-09-30 21:10', '停服中的一天'),
        _ep(3, '2026-10-01 22:00', '2026-10-01 22:10', '昨天的事'),
        _ep(4, '2026-10-02 10:00', '2026-10-02 10:10', '今天还没到整理时间'),
    ]
    with mem.state_scope(udir):
        data = mem._empty()
        data['episodes'] = [dict(e) for e in eps]
        data['last_induct_episode_id'] = 4
        mem.save(data)

    now = datetime.datetime(2026, 10, 2, 12, 0).timestamp()
    old_enabled = memory_review.enabled
    old_root = memory_review.persona.state_root
    memory_review.enabled = lambda: True
    memory_review.persona.state_root = lambda: root
    try:
        rep = memory_review.daily_init(now)
    finally:
        memory_review.enabled = old_enabled
        memory_review.persona.state_root = old_root
    with mem.state_scope(udir):
        data = mem.load()
    by_id = {e['id']: e for e in data['episodes']}
    check('初始化会补跑停服期间遗漏的逻辑日',
          rep.get('scopes', {}).get('10001', {}).get('days')
          == ['2026-09-29', '2026-09-30', '2026-10-01'], rep)
    check('补跑只到前一个逻辑日，今天的事件保持未整理',
          by_id[1].get('review_day') == '2026-09-29'
          and by_id[2].get('review_day') == '2026-09-30'
          and by_id[3].get('review_day') == '2026-10-01'
          and not by_id[4].get('review_day'), by_id)


def test_day_over_prompt_limit_is_chunked():
    import datetime
    base = datetime.datetime(2026, 10, 1, 8, 0)
    eps = []
    for i in range(1, 91):
        start = base + datetime.timedelta(minutes=i)
        eps.append(_ep(i, start.strftime('%Y-%m-%d %H:%M'),
                       (start + datetime.timedelta(minutes=1)).strftime(
                           '%Y-%m-%d %H:%M'),
                       '第%d件小事' % i, importance=1, turn_count=1))
    tmp = _setup(eps, details=False)
    calls = []

    def llm(prompt):
        calls.append(prompt)
        return json.dumps({'groups': [], 'drop': []}, ensure_ascii=False)

    rep = memory_review.review_scope(tmp, '2026-10-01', call_llm=llm)
    data = _load(tmp)
    alive = [e for e in data['episodes'] if not e.get('inactive')]
    check('单日超过 80 条会分批而不是丢掉最早的事件',
          len(calls) == 2 and rep.get('batches') == 2
          and rep.get('candidates') == 90, rep)
    check('分批后当天所有事件都标记为已整理',
          len(alive) == 90 and all(e.get('review_day') == '2026-10-01'
                                   for e in alive),
          {'alive': len(alive),
           'marked': sum(1 for e in alive if e.get('review_day'))})


def test_intimate_tag_gate():
    tmp = _setup([
        _ep(1, '2026-10-01 20:00', '2026-10-01 20:10', '聊起关系变化',
            tags=['关系转折', '告白']),
        _ep(2, '2026-10-01 20:20', '2026-10-01 20:30', '确认彼此心意',
            tags=['互相喜欢', '关系推进']),
    ])
    obj = {'groups': [{'ids': [1, 2], 'summary': '两人确认关系',
                       'importance': 2, 'tags': ['关系转折']}],
           'drop': []}
    _review(tmp, obj)
    data = _load(tmp)
    ep = data['episodes'][0]
    check('关系事件不会因模型误标而带上亲密闸门',
          '亲密' not in (ep.get('tags') or []), ep.get('tags'))

    tmp = _setup([
        _ep(1, '2026-10-01 20:00', '2026-10-01 20:10', '第一次亲密接触',
            tags=['亲密互动']),
        _ep(2, '2026-10-01 20:20', '2026-10-01 20:30', '继续温存',
            tags=['事后关怀']),
    ])
    obj = {'groups': [{'ids': [1, 2], 'summary': '一段亲密互动',
                       'importance': 2, 'tags': ['情感交流']}], 'drop': []}
    _review(tmp, obj)
    data = _load(tmp)
    ep = data['episodes'][0]
    check('原始标签证实是亲密事件时保留亲密闸门',
          '亲密' in (ep.get('tags') or []), ep.get('tags'))


def test_ambiguous_intimate_summary():
    tmp = _setup([
        _ep(1, '2026-10-01 20:00', '2026-10-01 20:10',
            '霜燃劝阻角色今晚进行过度亲密行为', tags=['关心', '调侃']),
        _ep(2, '2026-10-01 20:20', '2026-10-01 20:30',
            '两人就恢复能力展开暧昧博弈', tags=['暧昧互动', '言语博弈']),
    ])
    obj = {'groups': [{'ids': [1, 2], 'summary': '口头劝阻与暧昧博弈',
                       'importance': 2,
                       'tags': ['日常互动', '关心', '暧昧互动', '亲密']}],
           'drop': []}
    _review(tmp, obj)
    ep = _load(tmp)['episodes'][0]
    check('普通对话里出现「亲密」字样不会加亲密闸门',
          '亲密' not in (ep.get('tags') or []), ep.get('tags'))

    tmp = _setup([
        _ep(1, '2026-10-01 20:00', '2026-10-01 20:10', '两人发生性爱'),
        _ep(2, '2026-10-01 20:20', '2026-10-01 20:30', '事后温存'),
    ])
    obj = {'groups': [{'ids': [1, 2], 'summary': '一场性爱与事后温存',
                       'importance': 2, 'tags': ['情感交流']}], 'drop': []}
    _review(tmp, obj)
    ep = _load(tmp)['episodes'][0]
    check('源简述有明确性行为时仍保留亲密闸门',
          '亲密' in (ep.get('tags') or []), ep.get('tags'))


def test_prompt_keeps_intimate_details():
    prompt = cfg.memory_review_prompt('2026-10-01', '#1 摘要：亲密互动')
    check('二次总结提示词要求保留亲密细节',
          '具体的亲密行为' in prompt and '模糊说法' in prompt, prompt[:120])


def test_manual_gate():
    import datetime
    now_dt = datetime.datetime.now().replace(hour=12, minute=0, second=0,
                                             microsecond=0)
    now = now_dt.timestamp()
    today_ep = _ep(1, now_dt.strftime('%Y-%m-%d 13:00'),
                   now_dt.strftime('%Y-%m-%d 13:05'), '今天还没整理')
    old_ep = _ep(2, (now_dt - datetime.timedelta(days=2)).strftime('%Y-%m-%d 13:00'),
                 (now_dt - datetime.timedelta(days=2)).strftime('%Y-%m-%d 13:05'),
                 '历史事件')
    reviewed = _ep(3, now_dt.strftime('%Y-%m-%d 13:00'),
                   now_dt.strftime('%Y-%m-%d 13:05'), '今天的已整理事件',
                   review_day=now_dt.strftime('%Y-%m-%d'))
    original = memory_review.enabled
    memory_review.enabled = lambda: True
    try:
        check('开关打开时今天的未整理事件禁止收藏/删除',
              memory_review.can_manual(today_ep, now) is False, today_ep)
        check('历史事件不会因功能开启失去操作入口',
              memory_review.can_manual(old_ep, now) is True, old_ep)
        check('已二次总结的事件允许操作',
              memory_review.can_manual(reviewed, now) is True, reviewed)
    finally:
        memory_review.enabled = original
    memory_review.enabled = lambda: False
    try:
        check('开关关闭时所有事件保持原有行为',
              memory_review.can_manual(today_ep, now) is True, today_ep)
    finally:
        memory_review.enabled = original


def test_single_candidate_marks_without_model():
    tmp = _setup([
        _ep(1, '2026-10-01 20:00', '2026-10-01 20:10', '只有一件小事'),
    ])
    called = []

    def _boom(prompt):
        called.append(prompt)
        raise AssertionError('单条事件不应调用模型')

    rep = memory_review.review_scope(tmp, '2026-10-01', call_llm=_boom)
    data = _load(tmp)
    check('单条候选不调用模型，直接标记已总结',
          not called and rep.get('candidates') == 1
          and data['episodes'][0].get('review_day') == '2026-10-01',
          {'called': called, 'ep': data['episodes'][0]})


def test_uninducted_and_retry():
    tmp = _setup([
        _ep(1, '2026-10-01 20:00', '2026-10-01 20:10', '第一段'),
        _ep(2, '2026-10-01 20:20', '2026-10-01 20:30', '第二段'),
    ], last=0)
    obj = {'groups': [{'ids': [1, 2], 'summary': '同一件事',
                       'importance': 2, 'tags': []}], 'drop': []}
    rep = _review(tmp, obj)
    data = _load(tmp)
    check('含未归纳碎片时合并事件按新事件结算',
          data['episodes'][0].get('review_settled') is False,
          data['episodes'][0].get('review_settled'))
    rep2 = _review(tmp, obj)
    data2 = _load(tmp)
    check('同一天重复执行不会二次合并',
          rep2.get('skipped') and len(data2['episodes']) == 1, rep2)


def test_bad_model_output():
    tmp = _setup([
        _ep(1, '2026-10-01 20:00', '2026-10-01 20:10', '第一段'),
        _ep(2, '2026-10-01 20:20', '2026-10-01 20:30', '第二段'),
    ])
    before = _load(tmp)
    raised = False
    try:
        memory_review.review_scope(tmp, '2026-10-01', call_llm=lambda p: '不是 JSON')
    except RuntimeError:
        raised = True
    after = _load(tmp)
    check('模型输出不可用时抛错交由初始化重试', raised)
    check('失败时不改事件库', len(after['episodes']) == len(before['episodes'])
          and not after.get('memory_review'), after.get('memory_review'))


def main():
    global VERBOSE
    ap = argparse.ArgumentParser()
    ap.add_argument('-v', '--verbose', action='store_true')
    args = ap.parse_args()
    VERBOSE = args.verbose
    try:
        test_merge()
        test_channel_and_adjacency()
        test_cleanup_guards()
        test_favorite_and_review_marker()
        test_favorite_follows_about()
        test_history_backfill()
        test_superseded_intimate_is_reviewed()
        test_daily_init_catches_up_missed_days()
        test_day_over_prompt_limit_is_chunked()
        test_intimate_tag_gate()
        test_ambiguous_intimate_summary()
        test_prompt_keeps_intimate_details()
        test_manual_gate()
        test_single_candidate_marks_without_model()
        test_uninducted_and_retry()
        test_bad_model_output()
    finally:
        for d in TEMP_DIRS:
            shutil.rmtree(d, ignore_errors=True)
    ok = sum(1 for _, passed, _ in RESULTS if passed)
    print('\n%d/%d 通过' % (ok, len(RESULTS)))
    if ok != len(RESULTS):
        sys.exit(1)


if __name__ == '__main__':
    main()
