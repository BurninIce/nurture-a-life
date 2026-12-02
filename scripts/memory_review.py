# -*- coding: utf-8 -*-
"""每日事件二次总结：合并被话题缓冲切开的同一件事，清理无信息量短事件。

话题缓冲按容量强制的上限 24 轮闭合，一次几个小时的长场景会被切成多条事件。
检索层看到的是碎片，语义命中也被摊薄；这里在每天 04:00 初始化（缓冲收尾之后）
把截至前一天的**未整理事件**按逻辑日逐个让后台模型看一遍：

- 同渠道、时间前后相接、内容连续的多条 → 合并成一条（详情原文按时间拼接）；
- 纯寒暄/纯应和/重复确认且 importance=1 → 归档清理（可恢复）；
- 收藏、约定来源、亲密/关系标签、被记忆卡引用的事件不清理。

首次开启或中间停服时会自动补跑所有遗漏的逻辑日；补完之后每天只有前一天
有未整理事件，退化成一次日常整理。收藏碎片参与合并时，收藏标记只在归属
（about/about_uid）与合并事件一致时转移；混入不同群友的组不继承收藏。

默认关（MEMORY_REVIEW_ENABLED / 运行配置 memory_review_enabled）。所有改动
先在内存里算完再一次 save；被合并/清理的原事件进 deletions 归档，详情文件
移到 episodes_deleted，面板可恢复。合并事件带 review_settled：若所有碎片都已
归纳过，它只作为「已结算内容的重新分组」存在，不会让归纳再动一次数值。
"""
import datetime
import logging
import os
import time

import day_clock
import memory_card as mem
import memory_detail
import persona
import rp_config as cfg
from memory_util import (
    INTIMATE_TAG_WORDS, RELATION_EPISODE_TAGS, _live_supersedes, _parse_time,
    episode_time, is_reading_event,
)

LOG = logging.getLogger('memory_review')

MAX_GROUP = 24              # 单组最多合并几条（够覆盖一次几小时的长场景）
MAX_GAP_SEC = 4 * 3600      # 相邻碎片之间允许的空档；再久就是另一场了
MAX_SPAN_SEC = 16 * 3600    # 单组总跨度上限，防止把一天里所有事并成一条
MAX_DROP_ROUNDS = 6         # 超过这个轮数的「无信息量」不删（宁漏勿错）
MAX_PROMPT_EVENTS = 80      # 单次送给模型的事件上限，超出按时间顺序分批
MAX_SUMMARY_CHARS = 160     # 合并简述上限：给身份变化/约定/关键对话留出空间
MAX_TAGS = 24               # 合并事件的标签上限（原始事件仍是 5 个）

# 简述里只有「亲密」二字不够：像「劝阻今晚过度亲密」这样的普通对话也会命中。
# 作为没有源标签时的补充证据，只认明确的性/调教词。
INTIMATE_SUMMARY_WORDS = tuple(w for w in INTIMATE_TAG_WORDS if w != '亲密')


def enabled():
    """二次总结总开关：运行配置优先，回退代码默认（默认关）。"""
    try:
        import runtime_config as rc
        return bool(rc.get('memory_review_enabled',
                           getattr(cfg, 'MEMORY_REVIEW_ENABLED', False)))
    except Exception:
        return bool(getattr(cfg, 'MEMORY_REVIEW_ENABLED', False))


def can_manual(ep, now=None):
    """面板收藏/删除是否允许落到这条事件上。

    二次总结开启后，只有「已总结」或「当前逻辑日之前」的事件可人工操作：
    今天还没经过 04:00 整理的事件先锁住，避免收藏/删除落在会被合并的碎片上。
    历史事件不在每日窗口里，不能因为功能刚开启就失去原有操作入口。
    """
    if not enabled():
        return True
    if (ep or {}).get('review_day'):
        return True
    when = _parse_time(episode_time(ep))
    if when is None:
        return True
    try:
        return when.timestamp() < day_clock.day_start_ts(now)
    except Exception:
        return True


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clip(text, limit):
    return str(text or '').strip()[:limit]


def _window(day):
    """逻辑日 day 的 [开始, 下一天开始) 时间区间（本地 naive datetime）。"""
    d = datetime.datetime.strptime(day, '%Y-%m-%d')
    start = datetime.datetime.combine(d, datetime.time(0, 0)) + \
        datetime.timedelta(minutes=day_clock.start_minutes())
    return start, start + datetime.timedelta(days=1)


def _has_intimate_tags(tags):
    return any(w and w in str(tag or '')
               for tag in (tags or []) for w in INTIMATE_TAG_WORDS)


def _intimate_episode(ep):
    """亲密/敏感事件即使被取代链挡住检索，也要进二次总结。

    取代关系原本用于「旧事实被新事实推翻」，但模型也会把长场景的后续
    误判成对前一段的取代。若整条事件因此跳过整理，长篇亲密内容就只剩
    一条没有 review_day 的旧记录，面板的二次总结里永远看不到。
    """
    if _has_intimate_tags((ep or {}).get('tags')):
        return True
    text = str((ep or {}).get('summary') or '')
    return any(w and w in text for w in INTIMATE_TAG_WORDS)


def _protected_tags(tags):
    """关系事件与亲密事件都不参与清理，但两者不能混为一谈：
    关系转折/告白/回忆不是性内容，合并时不能自动补「亲密」标签。
    """
    for tag in tags or []:
        t = str(tag or '').strip()
        if not t:
            continue
        if t in RELATION_EPISODE_TAGS:
            return True
        if any(w and w in t for w in INTIMATE_TAG_WORDS):
            return True
    return False


def _event_ids(data):
    """卡片条目与约定引用的全部事件 id；清理时一并保护。"""
    card_refs, commit_refs = set(), set()
    for key in mem.CARD_ITEM_KEYS:
        for it in (data.get('card') or {}).get(key) or []:
            if isinstance(it, dict):
                card_refs.update(it.get('src') or it.get('source_episode_ids') or [])
    for c in data.get('commitments') or []:
        if isinstance(c, dict):
            commit_refs.update(c.get('source_episode_ids') or [])
    return card_refs, commit_refs


def _candidates(data, start, end):
    """逻辑日区间内重叠的、可参与合并/清理的事件。

    跳过「已被取代」的旧事件：它们已经从检索里退出，再并进新事件等于
    让旧内容复活。亲密/敏感事件例外——它们多数是被误判为「后续取代前段」
    的长场景碎片，跳过会让这部分内容永远进不了二次总结。取代链末端的
    新事件仍要参与，否则长场景的最后一段永远无法和前文并回去。收藏不挡
    候选——合并后收藏标记按归属转到新事件，否则一个碎片被收藏就会把整段
    长场景卡在原地。

    已带 review_day 的事件不再进入候选：补跑历史时，前一天窗口会与当天
    边界事件重叠，跳过它们才不会把已经整理过的内容再并一次。候选不再在
    这里截断，交给 review_data 按 MAX_PROMPT_EVENTS 分批。
    """
    blocked = {rel.get('old') for rel in _live_supersedes(data)}
    out = []
    for e in data.get('episodes') or []:
        if not isinstance(e, dict) or e.get('inactive'):
            continue
        eid = _as_int(e.get('id'), 0)
        if not eid or (eid in blocked and not _intimate_episode(e)):
            continue
        if e.get('review_day') or is_reading_event(e):
            continue
        begin = _parse_time(episode_time(e))
        finish = _parse_time(e.get('time') or episode_time(e))
        if begin is None and finish is None:
            continue
        begin = begin or finish
        finish = finish or begin
        # 跨逻辑日边界的事件（比如 03:50 开始、04:10 结束）两边都算；
        # 只要求与前一天窗口有交集，避免整晚的长场景被切开。
        if begin >= end or finish < start:
            continue
        out.append(e)
    out.sort(key=lambda x: (_parse_time(episode_time(x)) or datetime.datetime.max,
                            _as_int(x.get('id'), 0)))
    return out


def _owner_key(ep):
    """事件归属：被 @ 的群友优先，空值表示这段说的是当前对话人自己。"""
    return (str((ep or {}).get('about_uid') or '').strip(),
            str((ep or {}).get('about') or '').strip())


def _same_owner(a, b):
    if a == b:
        return True
    # 两边都有 uid 时以 uid 为准；只有一边有 uid 时退回昵称比对。
    if a[0] and b[0]:
        return False
    if a[1] and b[1]:
        return a[1] == b[1]
    return False


def _channel_label(channel):
    return {'private': '私聊', 'group': '群聊'}.get(channel or '', channel or '?')


def _event_line(e):
    begin = _parse_time(episode_time(e))
    finish = _parse_time(e.get('time') or episode_time(e))
    span = '%s→%s' % (begin.strftime('%m-%d %H:%M') if begin else '?',
                      finish.strftime('%m-%d %H:%M') if finish else '?')
    bits = ['#%s' % e.get('id'),
            '[%s]' % _channel_label(e.get('channel')),
            span,
            '%s轮' % _as_int(e.get('turn_count'), 0),
            '重要度%s' % _as_int(e.get('importance'), 1)]
    for label, key, limit in (('场景', 'scene', 30), ('情绪', 'emotion', 12)):
        val = _clip(e.get(key), limit)
        if val:
            bits.append('%s:%s' % (label, val))
    tags = [str(t).strip() for t in (e.get('tags') or []) if str(t).strip()]
    if tags:
        bits.append('标签:%s' % ','.join(tags[:8]))
    head = ' '.join(bits)
    line = '%s 摘要：%s' % (head, _clip(e.get('summary'), 120) or '（无摘要）')
    # 简述之外再给一小截双方原话，合并时身份变化、约定、关键对话才有据可依；
    # 只取索引里已有的首尾摘录，不额外读详情、不扩大模型输入。
    said = []
    if _clip(e.get('user_said'), 60):
        said.append('用户：「%s」' % _clip(e.get('user_said'), 60))
    if _clip(e.get('character_said'), 60):
        said.append('%s：「%s」' % (cfg.self_name(), _clip(e.get('character_said'), 60)))
    if said:
        line += ' 关键原话：' + '；'.join(said)
    return line


def _default_llm(prompt):
    from rp_common import chat_channel
    return chat_channel(
        'aux',
        [{'role': 'system', 'content': '只输出 JSON。'},
         {'role': 'user', 'content': prompt}],
        temperature=0, max_tokens=2000, quiet=True, allow_fallback=False)


def _merge_event(eps, spec, marker):
    """按模型给出的组信息构造合并事件；返回 None 表示这组不采用。"""
    ids = [_as_int(e.get('id'), 0) for e in eps]
    if len(ids) < 2 or len(set(ids)) != len(ids):
        return None
    starts = [_parse_time(episode_time(e)) for e in eps]
    ends = [_parse_time(e.get('time') or episode_time(e)) for e in eps]
    starts = [x for x in starts if x]
    ends = [x for x in ends if x]
    if not starts or not ends:
        return None
    summary = _clip(spec.get('summary'), MAX_SUMMARY_CHARS)
    if not summary:
        parts = []
        for e in eps:
            s = _clip(e.get('summary'), 40)
            if s and s not in parts:
                parts.append(s)
        summary = '；'.join(parts)[:MAX_SUMMARY_CHARS]
    if not summary:
        return None
    try:
        importance = int(spec.get('importance'))
    except (TypeError, ValueError):
        importance = 0
    importance = max([importance] + [_as_int(e.get('importance'), 1) for e in eps])
    importance = max(1, min(3, importance))

    tags = []
    for e in eps:
        for t in e.get('tags') or []:
            t = _clip(t, 20)
            if t and t not in tags:
                tags.append(t)
    for t in spec.get('tags') or []:
        t = _clip(t, 20)
        if t and t not in tags:
            tags.append(t)
    # 模型容易把「告白/关系推进」也标成「亲密」，但检索层把「亲密」当作
    # 性内容闸门；没有原始标签或原始简述佐证时，不能凭合并结果自己加。
    source_intimate = _has_intimate_tags(
        [t for e in eps for t in (e.get('tags') or [])])
    source_intimate = source_intimate or any(
        any(w in (e.get('summary') or '') for w in INTIMATE_SUMMARY_WORDS)
        for e in eps)
    extra_intimate = _has_intimate_tags([t for t in tags if t != '亲密'])
    if source_intimate or extra_intimate:
        if '亲密' not in tags:
            tags.insert(0, '亲密')
    elif '亲密' in tags:
        tags = [t for t in tags if t != '亲密']
    tags = tags[:MAX_TAGS]

    speakers = []
    for e in eps:
        for name in str(e.get('speaker') or '').split('、'):
            name = name.strip()
            if name and name not in speakers:
                speakers.append(name)
    abouts = {e.get('about') for e in eps if e.get('about')}
    uids = {e.get('about_uid') for e in eps if e.get('about_uid')}
    about = abouts.pop() if len(abouts) == 1 else ''
    about_uid = uids.pop() if len(uids) == 1 else ''
    about_tag = ''
    if about and about_uid and len({e.get('about_tag') for e in eps}) == 1:
        about_tag = (eps[0].get('about_tag') or '')[:mem.ABOUT_TAG_CHARS]
    else:
        about, about_uid = '', ''

    def _join(key, limit=600):
        parts = []
        for e in eps:
            s = _clip(e.get(key), 200)
            if s:
                parts.append(s)
        return '；'.join(parts)[:limit]

    context = ''
    for e in eps:
        context = _clip(e.get('context'), 80) or context
    eligible = any(e.get('card_eligible') is not False for e in eps)
    settled = all(eid <= marker for eid in ids)
    owner = (about_uid, about)
    favorite = any(e.get('favorite') and _same_owner(_owner_key(e), owner)
                   for e in eps)
    return {
        'summary': summary,
        'scene': _clip(spec.get('scene'), 20) or _clip(eps[-1].get('scene'), 20),
        'emotion': _clip(spec.get('emotion'), 10) or _clip(eps[-1].get('emotion'), 10),
        'importance': importance,
        'tags': tags,
        'user_said': _join('user_said'),
        'character_said': _join('character_said'),
        'time': max(ends).strftime('%Y-%m-%d %H:%M'),
        'start_time': min(starts).strftime('%Y-%m-%d %H:%M'),
        'channel': eps[0].get('channel') or '',
        'speaker': '、'.join(speakers[:3]) or '你',
        'context': context,
        'about': about,
        'about_uid': about_uid,
        'about_tag': about_tag,
        'card_eligible': eligible,
        'archive_reason': '' if eligible else (eps[-1].get('archive_reason') or
                                               'review_low_worth'),
        'favorite': bool(favorite),
        'inactive': False,
        'detail_version': 0,
        'turn_count': 0,
        'review_merged_from': ids,
        'review_settled': bool(settled),
    }


def _validate(obj, candidates, marker, card_refs, commit_refs):
    """把模型输出收敛成可执行的 groups / drops；一切越界都丢弃。"""
    by_id = {_as_int(e.get('id'), 0): e for e in candidates}
    seq = {}
    for e in candidates:
        seq.setdefault(e.get('channel') or '', []).append(_as_int(e.get('id'), 0))
    pos = {}
    for channel, ids in seq.items():
        for i, eid in enumerate(ids):
            pos[eid] = (channel, i)

    groups, used = [], set()
    for spec in (obj.get('groups') or []):
        if not isinstance(spec, dict):
            continue
        ids = []
        for v in spec.get('ids') or []:
            eid = _as_int(v, 0)
            if eid and eid not in ids:
                ids.append(eid)
        if len(ids) < 2 or len(ids) > MAX_GROUP or any(i in used for i in ids):
            continue
        eps = [by_id.get(i) for i in ids]
        if any(e is None for e in eps):
            continue
        channels = {e.get('channel') or '' for e in eps}
        if len(channels) != 1:
            continue
        channel = channels.pop()
        seq_ids = seq.get(channel) or []
        try:
            places = sorted(seq_ids.index(i) for i in ids)
        except ValueError:
            continue
        if places != list(range(places[0], places[0] + len(places))):
            continue
        ordered = [by_id[seq_ids[i]] for i in places]
        starts = [_parse_time(episode_time(e)) for e in ordered]
        ends = [_parse_time(e.get('time') or episode_time(e)) for e in ordered]
        if any(x is None for x in starts) or any(x is None for x in ends):
            continue
        if any((starts[i] - ends[i - 1]).total_seconds() > MAX_GAP_SEC
               for i in range(1, len(ordered))):
            continue
        if (ends[-1] - starts[0]).total_seconds() > MAX_SPAN_SEC:
            continue
        merged = _merge_event(ordered, spec, marker)
        if merged is None:
            continue
        used.update(ids)
        groups.append((ordered, merged))

    drops, dropped = [], set()
    for row in (obj.get('drop') or []):
        if not isinstance(row, dict):
            continue
        eid = _as_int(row.get('id'), 0)
        ep = by_id.get(eid)
        if ep is None or eid in used or eid in dropped:
            continue
        if not _drop_allowed(ep, card_refs, commit_refs):
            continue
        dropped.add(eid)
        drops.append((ep, _clip(row.get('reason'), 80) or '模型判定无信息量'))
    return groups, drops


def _drop_allowed(ep, card_refs, commit_refs):
    """清理只对真正无信息量的短事件开放；任何可能承载关系的都不动。"""
    eid = _as_int(ep.get('id'), 0)
    if not eid or ep.get('favorite') or ep.get('review_merged_from'):
        return False
    if _as_int(ep.get('importance'), 1) > 1:
        return False
    if _as_int(ep.get('turn_count'), 0) > MAX_DROP_ROUNDS:
        return False
    if ep.get('about') or ep.get('about_uid') or ep.get('about_tag'):
        return False
    if _protected_tags(ep.get('tags')):
        return False
    if eid in card_refs or eid in commit_refs:
        return False
    return True


def _remap_refs(it, mapping, drop_ids):
    """卡片条目来源重映射；返回 (是否有改动, 是否已无来源)。"""
    field = 'src' if 'src' in it else (
        'source_episode_ids' if 'source_episode_ids' in it else '')
    if not field:
        return False, False
    refs = list(it.get(field) or [])
    if not refs:
        return False, False
    out, touched = [], False
    for r in refs:
        if r in mapping:
            touched = True
            r = mapping[r]
        elif r in drop_ids:
            touched = True
            continue
        if r not in out:
            out.append(r)
    if touched:
        it[field] = out
    return touched, not out


def _apply(data, day, groups, drops):
    """把所有变更写进 data（不落盘）；返回报告与需要移走的源详情 id。"""
    marker = _as_int(data.get('last_induct_episode_id'), 0)
    mapping, removed = {}, set()
    merged_info = []
    for eps, ep in groups:
        ep['review_day'] = day
        mem.add_episode(data, ep)
        for e in eps:
            eid = _as_int(e.get('id'), 0)
            mapping[eid] = ep['id']
            removed.add(eid)
        merged_info.append((ep, eps))
    drop_ids = {_as_int(ep.get('id'), 0) for ep, _ in drops}
    removed.update(drop_ids)

    base_dir = mem.state_dir()
    for ep, eps in merged_info:
        sources = [(e, memory_detail.read(base_dir, _as_int(e.get('id'), 0)))
                   for e in eps]
        detail = memory_detail.build_merged(ep, sources)
        ep['recap'] = (detail.get('recap') or '')[:memory_detail.RECAP_CHARS]
        ep['beats'] = list(detail.get('beats') or [])[:4]
        ep['turn_count'] = detail.get('turn_count') or 0
        ep['char_count'] = detail.get('char_count') or 0
        if memory_detail.write(base_dir, detail):
            ep['detail_version'] = memory_detail.DETAIL_VERSION
        else:
            ep['detail_version'] = 0
            ep['turns'] = detail.get('turns') or []

    data['episodes'] = [e for e in data.get('episodes') or []
                        if _as_int(e.get('id'), 0) not in removed]
    card = data.get('card') or {}
    for key in mem.CARD_ITEM_KEYS:
        rows = []
        for it in card.get(key) or []:
            if not isinstance(it, dict):
                rows.append(it)
                continue
            touched, empty = _remap_refs(it, mapping, drop_ids)
            if empty:
                continue
            rows.append(it)
        card[key] = rows
    for c in data.get('commitments') or []:
        if not isinstance(c, dict):
            continue
        refs = list(c.get('source_episode_ids') or [])
        if not refs:
            continue
        out = []
        for r in refs:
            if r in mapping:
                r = mapping[r]
            elif r in drop_ids:
                continue
            if r not in out:
                out.append(r)
        c['source_episode_ids'] = out
    data['supersedes'] = [r for r in data.get('supersedes') or []
                          if not (isinstance(r, dict)
                                  and {r.get('old'), r.get('new')} & removed)]
    if marker in removed:
        data['last_induct_episode_id'] = max(
            [_as_int(e.get('id'), 0) for e in data['episodes']
             if _as_int(e.get('id'), 0) < marker], default=0)

    ts = mem.now_str()
    archive = data.setdefault('deletions', [])
    for ep, eps in merged_info:
        archive.append({
            'ts': ts,
            'kind': 'memory_review_merge',
            'reason': '二次总结：同一件事合并为 #%s' % ep['id'],
            'episodes': [dict(e) for e in eps],
        })
    for ep, why in drops:
        archive.append({
            'ts': ts,
            'kind': 'memory_review_cleanup',
            'reason': '二次总结：清理无信息量事件（%s）' % why,
            'episodes': [dict(ep)],
        })
    data['deletions'] = archive[-mem.MAX_DELETIONS:]
    return {
        'groups': [{'ids': [_as_int(e.get('id'), 0) for e in eps],
                    'new_id': ep['id']} for ep, eps in merged_info],
        'drops': [{'id': _as_int(ep.get('id'), 0), 'reason': why}
                  for ep, why in drops],
        'move_to_deleted': sorted(removed),
        'merged_from': {str(k): v for k, v in mapping.items()},
    }


def _review_batch(data, day, candidates, call_llm=None):
    """整理一批候选（不超过 MAX_PROMPT_EVENTS）；就地改 data，不落盘。"""
    if len(candidates) == 1:
        # 单条也标记为「已二次总结」：面板的收藏/删除只认这个标记。
        # 不调模型，单条不存在合并空间，清理规则也不该拿它开刀。
        candidates[0]['review_day'] = day
        return {'groups': [], 'drops': [], 'move_to_deleted': [],
                'merged_from': {}, 'candidates': 1}

    prompt = cfg.memory_review_prompt(day, '\n'.join(_event_line(e) for e in candidates))
    text = (call_llm or _default_llm)(prompt)
    obj = mem._loads_obj(text)
    if not isinstance(obj, dict):
        raise RuntimeError('二次总结模型没有返回可用 JSON（%d 字符）' % len(text or ''))

    card_refs, commit_refs = _event_ids(data)
    marker_id = _as_int(data.get('last_induct_episode_id'), 0)
    groups, drops = _validate(obj, candidates, marker_id, card_refs, commit_refs)
    if groups or drops:
        applied = _apply(data, day, groups, drops)
    else:
        applied = {'groups': [], 'drops': [], 'move_to_deleted': [],
                   'merged_from': {}}
    removed = set(applied.get('move_to_deleted') or [])
    for e in candidates:
        eid = _as_int(e.get('id'), 0)
        if eid not in removed and not e.get('review_day'):
            e['review_day'] = day
    report = dict(applied)
    report['candidates'] = len(candidates)
    return report


def review_data(data, day, call_llm=None, now=None):
    """就地整理 data 中逻辑日 day 的所有未整理事件；返回报告。

    单日超过 MAX_PROMPT_EVENTS 时按时间顺序分批送模型，避免像以前那样
    只取最近 80 条、把当天更早的事件永远留在未整理状态。没有候选时
    不改 data，也不写盘。
    """
    day = str(day or '')
    try:
        start, end = _window(day)
    except ValueError:
        raise ValueError('逻辑日格式应为 YYYY-MM-DD：%s' % day)
    candidates = _candidates(data, start, end)
    if not candidates:
        return {'day': day, 'skipped': True, 'dirty': False,
                'reason': 'no_candidates', 'candidates': 0}

    reports = []
    for i in range(0, len(candidates), MAX_PROMPT_EVENTS):
        reports.append(_review_batch(data, day,
                                     candidates[i:i + MAX_PROMPT_EVENTS],
                                     call_llm=call_llm))

    groups, drops, removed, merged_from = [], [], set(), {}
    for rep in reports:
        groups.extend(rep.get('groups') or [])
        drops.extend(rep.get('drops') or [])
        removed.update(rep.get('move_to_deleted') or [])
        merged_from.update(rep.get('merged_from') or {})
    data['memory_review'] = {
        'last_day': day,
        'ts': mem.now_str(),
        'groups': len(groups),
        'dropped': len(drops),
        'merged_from': merged_from,
    }
    return {'day': day, 'skipped': False, 'dirty': True,
            'candidates': len(candidates), 'batches': len(reports),
            'groups': groups, 'drops': drops,
            'move_to_deleted': sorted(removed)}


def review_scope(path, day, call_llm=None):
    """在一个用户记忆目录内跑二次总结并落盘；返回报告。"""
    with mem.state_scope(path):
        data = mem.load()
        report = review_data(data, day, call_llm=call_llm)
        if report.get('dirty'):
            # 写盘前留一份当天的自动快照（auto_backup 只留 14 天，不会无限增长）。
            # 此时磁盘上还是整理前的文件，正好作为回退点。
            mem.auto_backup()
            mem.save(data)
            for eid in report.get('move_to_deleted') or []:
                try:
                    memory_detail.move_to_deleted(mem.state_dir(), eid)
                except Exception:
                    LOG.exception('二次总结：源详情归档失败 #%s', eid)
        return report


def pending_days(data, until_day=None):
    """截至 until_day（含）仍有未整理事件的逻辑日，升序返回。"""
    until_day = str(until_day or day_clock.logical_yesterday())
    blocked = {rel.get('old') for rel in _live_supersedes(data)}
    days = set()
    for e in data.get('episodes') or []:
        if not isinstance(e, dict) or e.get('inactive') or e.get('review_day'):
            continue
        eid = _as_int(e.get('id'), 0)
        if not eid or (eid in blocked and not _intimate_episode(e)) \
                or is_reading_event(e):
            continue
        when = _parse_time(episode_time(e))
        if when is None:
            continue
        d = when.date()
        if when.hour * 60 + when.minute < day_clock.start_minutes():
            d -= datetime.timedelta(days=1)
        day = d.strftime('%Y-%m-%d')
        if day <= until_day:
            days.add(day)
    return sorted(days)


def review_history_scope(path, until_day=None, call_llm=None):
    """补齐该目录截至 until_day 的所有未整理逻辑日；返回逐日报告。

    每个逻辑日单独落盘、单独成批：首次开启或停服多天时自动补跑遗漏日期，
    某天失败不会让已完成的日期回退，下次从剩余未整理事件继续。
    """
    until_day = str(until_day or day_clock.logical_yesterday())
    with mem.state_scope(path):
        days = pending_days(mem.load(), until_day)
    if len(days) > 1:
        LOG.info('二次总结补跑 %s：%d 个逻辑日（%s → %s）',
                 os.path.basename(os.path.normpath(path)), len(days),
                 days[0], days[-1])
    reports = []
    for day in days:
        reports.append(review_scope(path, day, call_llm=call_llm))
    return {'until': until_day, 'days': days, 'reports': reports}


def daily_init(now=None):
    """04:00 初始化步骤：当前角色下每个用户目录补齐截至前一天的整理。

    正常时只有前一天有未整理事件；首次开启、初始化时间服务不在线或某天
    失败时，会按未整理事件逐日补跑，不需要额外的历史回填开关。
    """
    now = time.time() if now is None else float(now)
    if not enabled():
        return {'skipped': True, 'failed': []}
    day = day_clock.logical_yesterday(now)
    users_root = os.path.join(persona.state_root(), 'users')
    report = {'day': day, 'scopes': {}, 'failed': []}
    try:
        names = sorted(os.listdir(users_root))
    except OSError:
        return report
    for name in names:
        path = os.path.join(users_root, name)
        if not os.path.isfile(os.path.join(path, 'memory_card.json')):
            continue
        try:
            report['scopes'][name] = review_history_scope(path, day)
        except Exception:
            LOG.exception('二次总结失败（跳过，稍后重试）：%s', name)
            report['failed'].append(name)
    return report
