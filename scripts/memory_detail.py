# -*- coding: utf-8 -*-
"""事件详情存档：完整逐轮原文、recap、节拍、关键原话。

memory_card.json 只保存事件索引（摘要、时间、来源、importance）；完整经过
写到 state/personas/<id>/users/<uid>/episodes/<事件id>.json。这样长场景不会
因为 300 字拼接上限被压成前几轮，也不会把主记忆文件撑成几十 MB。

详情文件是**情景记忆**：只在相关回忆或用户明确追问时注入；卡片仍然是
蒸馏后的语义记忆。两者分开，角色不会因为细节过多而每轮都跑偏。
"""
import json
import os
import re

import rp_config as cfg

DETAIL_VERSION = 1
DETAIL_DIR = 'episodes'
DELETED_DIR = 'episodes_deleted'
MAX_TURN_CHARS = 4000       # 单侧单轮的安全上限，防止异常超长文本撑爆文件
MAX_TURNS = 96              # 正常话题最多 24 轮；这里只做异常保护
MERGE_MAX_TURNS = 1000      # 二次总结合并长场景时的保护上限（源详情另有归档）
MERGE_MAX_TAGS = 24         # 二次总结合并事件的标签上限（原始事件仍是 8）
RECAP_CHARS = 240
BEAT_CHARS = 60
QUOTE_CHARS = 160
MAX_BEATS = 8
MAX_QUOTES = 4


def detail_dir(base_dir):
    return os.path.join(base_dir, DETAIL_DIR)


def deleted_dir(base_dir):
    return os.path.join(base_dir, DELETED_DIR)


def path_for(base_dir, ep_id):
    try:
        eid = int(ep_id)
    except (TypeError, ValueError):
        return ''
    return os.path.join(detail_dir(base_dir), '%06d.json' % eid)


def _deleted_path_for(base_dir, ep_id):
    try:
        eid = int(ep_id)
    except (TypeError, ValueError):
        return ''
    return os.path.join(deleted_dir(base_dir), '%06d.json' % eid)


def _write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def write(base_dir, detail):
    """写一条事件详情。失败返回 False；调用方应把 turns 内联回索引兜底。"""
    try:
        path = path_for(base_dir, detail.get('id'))
        if not path:
            return False
        _write_json(path, detail)
        return True
    except (OSError, TypeError, ValueError):
        return False


def read(base_dir, ep_id):
    path = path_for(base_dir, ep_id)
    if not path:
        return None
    try:
        with open(path, encoding='utf-8') as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def read_many(base_dir, ep_ids):
    out = {}
    for eid in ep_ids or []:
        detail = read(base_dir, eid)
        if detail:
            out[eid] = detail
    return out


def move_to_deleted(base_dir, ep_id):
    """事件被人工删除时把详情移到 episodes_deleted/，恢复时移回。"""
    src = path_for(base_dir, ep_id)
    dst = _deleted_path_for(base_dir, ep_id)
    if not src or not os.path.exists(src):
        return False
    try:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        os.replace(src, dst)
        return True
    except OSError:
        return False


def restore_from_deleted(base_dir, ep_id):
    src = _deleted_path_for(base_dir, ep_id)
    dst = path_for(base_dir, ep_id)
    if not src or not os.path.exists(src):
        return False
    try:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        os.replace(src, dst)
        return True
    except OSError:
        return False


def _clip(text, limit):
    s = str(text or '').strip()
    return s[:limit] if s else ''


def build(span, ep, channel=''):
    """从待提交的 span 建详情对象（尚未调用 chronicler）。"""
    turns = []
    for r in list(span or [])[:MAX_TURNS]:
        user = _clip(r.get('user'), MAX_TURN_CHARS)
        reply = _clip(r.get('reply'), MAX_TURN_CHARS)
        if not user and not reply:
            continue
        turns.append({
            'time': r.get('time') or '',
            'speaker': (r.get('speaker') or '').strip()[:20] or '你',
            'user': user,
            'reply': reply,
        })
    first_time = turns[0]['time'] if turns else (ep.get('start_time') or '')
    last_time = turns[-1]['time'] if turns else (ep.get('time') or '')
    names = []
    for t in turns:
        n = t.get('speaker') or ''
        if n and n not in names:
            names.append(n)
    return {
        'detail_version': DETAIL_VERSION,
        'id': ep.get('id'),
        'channel': channel or ep.get('channel') or '',
        'start_time': first_time,
        'end_time': last_time,
        'summary': _clip(ep.get('summary'), 160),
        'scene': _clip(ep.get('scene'), 40),
        'emotion': _clip(ep.get('emotion'), 20),
        'importance': ep.get('importance') or 1,
        'tags': list(ep.get('tags') or [])[:8],
        'speakers': names[:5],
        'turn_count': len(turns),
        'char_count': sum(len(t['user']) + len(t['reply']) for t in turns),
        'recap': '',
        'beats': [],
        'quotes': [],
        'turns': turns,
        'quality': 'pending',
    }


def build_merged(ep, sources):
    """把多条同源事件详情并成一份（二次总结用）。

    sources: [(源事件 dict, 详情 dict 或空)]，调用方按事件顺序传入。
    逐轮原文照抄，不重新问模型：合并只改变索引粒度，不能借机改写原话。
    recap/节拍/原话从各源详情汇总，原话由 apply_chronicle 再对合并后的全文校验。
    """
    turns, seen = [], set()
    for src_ep, detail in sources:
        rows = (detail or {}).get('turns') or src_ep.get('turns') or []
        if not rows:
            # 早期事件可能只有索引里的首尾摘录；宁可只留这两句，也不要凭空补。
            rows = [{'time': src_ep.get('time') or '',
                     'speaker': (src_ep.get('speaker') or '').split('、')[0] or '你',
                     'user': src_ep.get('user_said') or '',
                     'reply': src_ep.get('character_said') or ''}]
        for r in rows:
            user = _clip(r.get('user'), MAX_TURN_CHARS)
            reply = _clip(r.get('reply'), MAX_TURN_CHARS)
            if not user and not reply:
                continue
            speaker = (r.get('speaker') or '').strip()[:20] or '你'
            when = r.get('time') or ''
            key = (when, speaker, user, reply)
            if key in seen:
                continue
            seen.add(key)
            turns.append({'time': when, 'speaker': speaker,
                          'user': user, 'reply': reply})
            if len(turns) >= MERGE_MAX_TURNS:
                break
        if len(turns) >= MERGE_MAX_TURNS:
            break
    # 事件碎片本身就是时间顺序；仍按时间排一次，容忍跨零点与乱序详情。
    turns.sort(key=lambda t: (not bool(t.get('time')), t.get('time') or ''))
    times = [t['time'] for t in turns if t.get('time')]
    names = []
    for t in turns:
        if t['speaker'] not in names:
            names.append(t['speaker'])

    recap_parts, beats, quotes = [], [], []
    for src_ep, detail in sources:
        d = detail or {}
        recap = _clip(d.get('recap') or src_ep.get('recap'), RECAP_CHARS)
        if recap and recap not in recap_parts:
            recap_parts.append(recap)
        for b in (d.get('beats') or src_ep.get('beats') or []):
            b = _clip(b, BEAT_CHARS)
            if b and b not in beats:
                beats.append(b)
        for q in (d.get('quotes') or []):
            if isinstance(q, dict) and q.get('text'):
                quotes.append({'who': q.get('who') or 'user',
                               'text': _clip(q.get('text'), QUOTE_CHARS)})
    detail = {
        'detail_version': DETAIL_VERSION,
        'id': ep.get('id'),
        'channel': ep.get('channel') or '',
        'start_time': (times[0] if times else ep.get('start_time') or ''),
        'end_time': (times[-1] if times else ep.get('time') or ''),
        'summary': _clip(ep.get('summary'), 160),
        'scene': _clip(ep.get('scene'), 40),
        'emotion': _clip(ep.get('emotion'), 20),
        'importance': ep.get('importance') or 1,
        'tags': list(ep.get('tags') or [])[:MERGE_MAX_TAGS],
        'speakers': names[:5],
        'turn_count': len(turns),
        'char_count': sum(len(t['user']) + len(t['reply']) for t in turns),
        'recap': '',
        'beats': [],
        'quotes': [],
        'turns': turns,
        'quality': 'pending',
    }
    apply_chronicle(detail, {
        'recap': '；'.join(recap_parts)[:RECAP_CHARS],
        'beats': beats[:MAX_BEATS],
        'quotes': quotes[:MAX_QUOTES],
        'importance': ep.get('importance'),
        'tags': ep.get('tags'),
    }, max_tags=MERGE_MAX_TAGS)
    if not detail.get('recap') or not detail.get('beats'):
        fallback(detail)
    return detail


def transcript_text(detail, max_chars=24000):
    """给 chronicler 看的逐轮文本；超长时保留头尾，不把开头整段丢掉。"""
    turns = detail.get('turns') or []
    lines = []
    for t in turns:
        when = t.get('time') or ''
        user = t.get('user') or ''
        reply = t.get('reply') or ''
        if user:
            lines.append('[%s] %s说：「%s」' % (when, t.get('speaker') or '你', user))
        if reply:
            lines.append('[%s] %s说：「%s」' % (when, cfg.self_name(), reply))
    text = '\n'.join(lines)
    if max_chars and len(text) > max_chars:
        head = text[:max_chars * 2 // 3]
        tail = text[-(max_chars // 3):]
        text = head + '\n…（中间省略）…\n' + tail
    return text


def _parse_obj(text):
    m = re.search(r'\{.*\}', text or '', re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except (TypeError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _valid_quote(text, full):
    q = _clip(text, QUOTE_CHARS)
    if not q:
        return ''
    # 原文逐字校验：模型改写过的话不进详情，避免把编造当成回忆。
    return q if q in full else ''


def apply_chronicle(detail, obj, max_tags=8):
    """合并 chronicler 输出；任何字段不合法都忽略，保留兜底内容。"""
    if not isinstance(obj, dict):
        return detail
    full = transcript_text(detail, max_chars=0)
    recap = _clip(obj.get('recap'), RECAP_CHARS)
    if recap:
        detail['recap'] = recap
    beats = []
    for b in (obj.get('beats') or [])[:MAX_BEATS]:
        b = _clip(b, BEAT_CHARS)
        if b:
            beats.append(b)
    if beats:
        detail['beats'] = beats
    quotes = []
    for q in (obj.get('quotes') or [])[:MAX_QUOTES]:
        if not isinstance(q, dict):
            continue
        who = str(q.get('who') or '').strip().lower()
        if who in ('她', 'character', 'assistant'):
            who = 'character'
        elif who in ('你', '用户', 'user'):
            who = 'user'
        else:
            continue
        text = _valid_quote(q.get('text'), full)
        if text:
            quotes.append({'who': who, 'text': text})
    if quotes:
        detail['quotes'] = quotes
    try:
        importance = max(1, min(3, int(obj.get('importance'))))
        detail['importance'] = importance
    except (TypeError, ValueError):
        pass
    tags = [_clip(t, 20) for t in (obj.get('tags') or []) if _clip(t, 20)]
    if tags:
        detail['tags'] = tags[:max_tags]
    if detail.get('recap') and detail.get('beats'):
        detail['quality'] = 'chronicle'
    return detail


def fallback(detail):
    """模型不可用时的可读兜底：摘要 + 首尾原话，绝不丢事件。"""
    turns = detail.get('turns') or []
    summary = detail.get('summary') or ''
    if not detail.get('recap'):
        detail['recap'] = summary
    beats = []
    for t in turns:
        u = _clip(t.get('user'), BEAT_CHARS)
        if u:
            beats.append(u)
        if len(beats) >= MAX_BEATS:
            break
    if not detail.get('beats'):
        detail['beats'] = beats
    quotes = []
    for t in turns:
        if t.get('user'):
            quotes.append({'who': 'user', 'text': _clip(t['user'], QUOTE_CHARS)})
            break
    for t in reversed(turns):
        if t.get('reply'):
            quotes.append({'who': 'character', 'text': _clip(t['reply'], QUOTE_CHARS)})
            break
    if not detail.get('quotes'):
        detail['quotes'] = quotes
    if detail.get('quality') == 'pending':
        detail['quality'] = 'fallback'
    return detail


def chronicle(detail, model, think, channel, gen_llm):
    """调用场景档案员补 recap/节拍/原话；失败走本地兜底。"""
    try:
        prompt = cfg.chronicle_prompt(
            transcript_text(detail), summary=detail.get('summary') or '',
            scene=detail.get('scene') or '', emotion=detail.get('emotion') or '')
        text = gen_llm(prompt, model=model, think=think, channel=channel,
                       num_predict=1200)
        apply_chronicle(detail, _parse_obj(text))
    except Exception:
        pass
    return fallback(detail)
