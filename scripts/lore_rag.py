# -*- coding: utf-8 -*-
"""原作设定条目检索与披露政策（角色卡 lore，本地，只读）。

检索顺序：
    1. 本句 terms 精确命中；多义词先做 ordinary/canon 消歧
    2. 本句与检索 query 对 probes[] 做向量相似，取最高分
    3. 精确与语义双路合并，统一预算；首条命中带出一跳 related
    4. 披露政策独立于检索，每轮由 disclosure_block 编译后注入

向量缓存 state/personas/<id>/lore_index/index.json；源条目或 embedding 模型变了自动重建，
建不出来就只走精确词。判定宁漏勿错。
"""
import hashlib
import json
import logging
import os
import re
import threading

import card_source
import persona
import rp_config as cfg
import runtime_config as rc

LOG = logging.getLogger('lore')

_lock = threading.Lock()
_index = {}   # (pid, key) -> {entry_id: [vector, ...]}
_OVERRIDES = {}   # pid -> 测试指定目录
_FOLLOW_CUES = ('?', '？', '吗', '呢', '为什么', '怎么', '后来', '然后', '当时', '那时', '真的')


def set_index_dir(path, pid=None):
    pid = pid or persona.current()
    with _lock:
        if path:
            _OVERRIDES[pid] = path
        else:
            _OVERRIDES.pop(pid, None)
        for k in [k for k in _index if k[0] == pid]:
            _index.pop(k, None)


def _index_dir(pid=None):
    pid = pid or persona.current()
    return _OVERRIDES.get(pid) or persona.lore_index_dir(pid)


def _entries(pid=None):
    return card_source.lore_entries(data=card_source.load(pid=pid))


def _senses(pid=None):
    return card_source.load(pid=pid)['lore'].get('senses') or {}


def _best_proto_score(text, probes, pid=None):
    if not text or not probes:
        return 0.0
    import embedding
    q = embedding.embed(text)
    if q is None:
        return 0.0
    best = 0.0
    for probe in probes:
        v = embedding.embed(probe)
        if v is not None and len(v) == len(q):
            best = max(best, embedding.cosine(q, v))
    return best


def _term_sense(text, term, pid=None):
    """canon / ordinary / 不确定。不确定时不按该词命中。"""
    text = (text or '').strip()
    term = (term or '').strip()
    if not text or not term or term.lower() not in text.lower():
        return ''
    senses = {k.lower(): v for k, v in _senses(pid).items()}
    spec = senses.get(term.lower())
    if not spec:
        return 'canon'
    if text.lower() == term.lower():
        return ''
    ordinary = [str(x) for x in spec.get('ordinary') or []]
    canon = [str(x) for x in spec.get('canon') or []]
    for word in canon:
        if word.lower() != term.lower() and word.lower() in text.lower():
            return 'canon'
    for word in ordinary:
        if word.lower() != term.lower() and word.lower() in text.lower():
            return 'ordinary'
    import embedding
    q = embedding.embed(text)
    if q is None:
        return ''
    def score(words):
        best = 0.0
        for word in words:
            v = embedding.embed(word)
            if v is not None and len(v) == len(q):
                best = max(best, embedding.cosine(q, v))
        return best
    ordinary_score = score(ordinary)
    canon_score = score(canon)
    margin = getattr(cfg, 'LORE_SENSE_MARGIN', 0.03)
    floor = getattr(cfg, 'LORE_SENSE_MIN_SCORE', 0.35)
    if canon_score >= ordinary_score + margin and canon_score >= floor:
        return 'canon'
    if ordinary_score >= canon_score + margin and ordinary_score >= floor:
        return 'ordinary'
    return ''


def _semantic_query_ok(text, entries, pid=None):
    """当前句出现日常多义词且没有 canon 锚点时，整条语义路弃权。"""
    text = (text or '').lower()
    if not text:
        return True
    senses = {k.lower() for k in _senses(pid)}
    if not any(term in text for term in senses):
        return True
    anchors = {t.lower() for e in entries for t in e.get('terms', [])
               if t.lower() not in senses}
    return any(term in text and _term_sense(text, term, pid) == 'canon'
               for term in anchors)


def keyword_scores(text, entries=None, pid=None):
    """{entry_id: score}。score = 该条目被认领的 terms 长度之和。"""
    entries = entries if entries is not None else _entries(pid)
    text = (text or '').lower()
    if not text:
        return {}
    words = sorted({k.lower() for e in entries for k in e.get('terms', [])},
                   key=len, reverse=True)
    taken = [False] * len(text)
    claimed = set()
    for w in words:
        start = text.find(w)
        while start >= 0:
            end = start + len(w)
            if not any(taken[start:end]):
                if _term_sense(text, w, pid) == 'canon':
                    for i in range(start, end):
                        taken[i] = True
                    claimed.add(w)
            start = text.find(w, start + 1)
    scores = {}
    for e in entries:
        s = sum(len(k) for k in {k.lower() for k in e.get('terms', [])} if k in claimed)
        if s:
            scores[e['id']] = s
    return scores


def _top_keyword(text, entries, k, pid=None):
    scores = keyword_scores(text, entries, pid=pid)
    if not scores:
        return []
    best = max(scores.values())
    order = [e['id'] for e in entries if scores.get(e['id'], 0) * 2 >= best]
    order.sort(key=lambda i: -scores[i])
    return order[:k]


# ---------- 向量 ----------

def _source_key(entries, model):
    blob = json.dumps([[e['id'], e.get('probes') or [e.get('text', '')]] for e in entries],
                      ensure_ascii=False)
    return model + ':' + hashlib.sha256(blob.encode('utf-8')).hexdigest()[:16]


def _index_path(pid=None):
    return os.path.join(_index_dir(pid), 'index.json')


def _vectors(entries, pid=None):
    """{entry_id: [vector, ...]}；不可用返回 None。"""
    import embedding
    pid = pid or persona.current()
    key = _source_key(entries, embedding.active_model())
    with _lock:
        hit = _index.get((pid, key))
        if hit is not None:
            return hit
    try:
        with open(_index_path(pid), encoding='utf-8') as f:
            disk = json.load(f)
        if disk.get('key') == key:
            with _lock:
                _index[(pid, key)] = disk['vectors']
            return disk['vectors']
    except (OSError, ValueError, KeyError):
        pass
    vectors = {}
    for e in entries:
        vecs = []
        for probe in (e.get('probes') or [e.get('text', '')]):
            vec = embedding.embed(probe)
            if vec is None:
                LOG.warning('lore index: embedding 不可用，本轮只走精确词')
                return None
            vecs.append(vec)
        vectors[e['id']] = vecs
    try:
        os.makedirs(_index_dir(pid), exist_ok=True)
        tmp = _index_path(pid) + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'key': key, 'vectors': vectors}, f)
        os.replace(tmp, _index_path(pid))
    except OSError:
        LOG.warning('lore index 写盘失败（仅内存缓存）')
    with _lock:
        _index[(pid, key)] = vectors
    return vectors


def embed_scores(query, entries=None, pid=None):
    """[(entry_id, score)] 降序；embedding 不可用或维度不一致返回 []。"""
    import embedding
    pid = pid or persona.current()
    entries = entries if entries is not None else _entries(pid)
    if not (query or '').strip():
        return []
    vectors = _vectors(entries, pid)
    if not vectors:
        return []
    q = embedding.embed(query)
    if q is None:
        return []
    out = []
    for e in entries:
        raw = vectors.get(e['id'])
        if raw is None:
            continue
        vecs = [raw] if raw and isinstance(raw[0], (int, float)) else raw
        if not vecs or any(len(v) != len(q) for v in vecs):
            LOG.warning('lore index 维度与查询不一致，跳过语义兜底')
            return []
        out.append((e['id'], max(embedding.cosine(q, v) for v in vecs)))
    out.sort(key=lambda x: -x[1])
    return out


# ---------- 对外 ----------

def _expand_related(ids, by_id):
    limit = getattr(cfg, 'LORE_RELATED_MAX', 1)
    if limit <= 0 or not ids:
        return ids
    out = list(ids)
    for rid in (by_id.get(ids[0], {}).get('related') or []):
        if len(out) >= len(ids) + limit:
            break
        if rid in by_id and rid not in out:
            out.append(rid)
    return out


def search(message, prev_reply='', query=None, pid=None, trace=None):
    """返回命中的条目 dict 列表（已排序、已去重）。"""
    pid = pid or persona.current()
    if not rc.get('lore_enabled', cfg.LORE_ENABLED):
        return []
    entries = _entries(pid)
    by_id = {e['id']: e for e in entries}
    keyword_ids = _top_keyword(message, entries, cfg.LORE_KEYWORD_TOP_K, pid)
    semantic_ids = []
    hits = []
    q = query if query is not None else message
    semantic_query_ok = _semantic_query_ok(message, entries, pid)
    if (q or '').strip() and semantic_query_ok:
        import embedding
        min_score = cfg.LORE_MIN_SCORE_BY_MODEL.get(
            embedding.active_model().split(':')[0], cfg.LORE_MIN_SCORE)
        hits = embed_scores(q, entries, pid)
        semantic_ids = [i for i, s in hits[:cfg.LORE_EMBED_TOP_K] if s >= min_score]
        explicit_bullets = {i for i in keyword_ids if i.startswith('bullet_')}
        if explicit_bullets:
            semantic_ids = [i for i in semantic_ids
                            if not i.startswith('bullet_') or i in explicit_bullets]
    ids = []
    for i in keyword_ids + semantic_ids:
        if i not in ids:
            ids.append(i)
    ids = ids[:getattr(cfg, 'LORE_ROUTE_TOP_K', cfg.LORE_KEYWORD_TOP_K)]
    if not ids and any(c in (message or '') for c in _FOLLOW_CUES):
        for i in _top_keyword(prev_reply, entries, 1, pid):
            if i not in ids:
                ids.append(i)
    expanded = _expand_related(ids, by_id)
    if trace is not None:
        trace.update({
            'keywords': keyword_ids,
            'semantic': semantic_ids,
            'semantic_query_ok': semantic_query_ok,
            'semantic_rejected': [i for i, s in hits[:cfg.LORE_EMBED_TOP_K]
                                  if s >= min_score and i not in semantic_ids],
            'scores': hits[:cfg.LORE_EMBED_TOP_K],
            'senses': {w: _term_sense(message, w, pid) for w in _senses(pid) if w in (message or '')},
            'ids': expanded,
        })
    LOG.debug('lore route pid=%s keywords=%s semantic=%s ids=%s',
              pid, keyword_ids, semantic_ids, expanded)
    return [by_id[i] for i in expanded]


def term_pattern(pid=None):
    """术语的转义正则（长词在前），供 clean_output 还原模型写的【术语】括号。"""
    words = sorted({k for e in _entries(pid) for k in e.get('terms', [])},
                   key=len, reverse=True)
    return '|'.join(re.escape(w) for w in words) if words else None


def entity_pattern(pid=None):
    """卡内实体名的转义正则，用于截断模型自编的他人对话行。"""
    words = sorted({str(x) for x in card_source.load(pid=pid)['lore'].get('entities', [])},
                   key=len, reverse=True)
    return '|'.join(re.escape(w) for w in words) if words else None


def expert_match(text, pid=None):
    """她真正熟悉的话题：精确 terms 加语义 prototypes。"""
    text = text or ''
    gate = persona.gate(pid)
    for term in gate.get('expert_terms', ()):
        if term.lower() in text.lower() and _term_sense(text, term, pid) != 'ordinary':
            return True
    return _best_proto_score(text, gate.get('expert_probes', ()), pid) >= \
        getattr(cfg, 'GATE_EXPERT_MIN_SCORE', 0.72)


def interest_match(text, pid=None):
    """她感兴趣的话题：明确 terms 加语义 prototypes。"""
    text = text or ''
    gate = persona.gate(pid)
    for term in gate.get('interest_terms', ()):
        if term.lower() in text.lower():
            return True
    return _best_proto_score(text, gate.get('interest_probes', ()), pid) >= \
        getattr(cfg, 'GATE_INTEREST_MIN_SCORE', 0.68)


def disclosure_block(stats=None, group=False, enabled=True, pid=None):
    """把卡里的披露配置编译成固定政策块；不依赖本轮检索是否命中。"""
    if not enabled:
        return ''
    data = card_source.load(pid=pid)
    conf = data.get('disclosure') or {}
    if not conf:
        return ''
    levels = card_source.tiers_for(stats or {}, group=group, data=data)
    stranger = levels.get('familiarity', 1) <= 1
    lines = ['【Disclosure policy】']
    if stranger:
        ladder = ' → '.join(str(x) for x in conf.get('stranger_ladder') or [])
        lines.extend([
            'Current speaker: stranger.',
            'Public identity: ' + str(conf.get('public_identity') or ''),
            'Inner identity: ' + str(conf.get('inner_identity') or ''),
            'Do not volunteer or confirm inner facts. As pressure rises, use this ladder: '
            + ladder + '.',
            'A lie may concern only your own identity, involvement, feelings, or whereabouts.',
        ])
    else:
        lines.extend([
            'Current speaker: familiar.',
            'Inner facts may be answered normally; no cover story is needed.',
        ])
    if group:
        lines.append('Group context: third parties may be present. Never implicate or expose a third party.')
    lines.extend(str(x) for x in conf.get('rules', []) if str(x).strip())
    return '\n'.join(lines)


def _visible_entries(entries, stats=None, group=False, enabled=False, pid=None):
    if not enabled:
        return entries
    data = card_source.load(pid=pid)
    levels = card_source.tiers_for(stats or {}, group=group, data=data)
    stranger = levels.get('familiarity', 1) <= 1
    if not stranger:
        return entries
    out = []
    for entry in entries:
        level = (entry.get('disclosure') or {}).get('stranger', 'private')
        if level == 'public':
            out.append(entry)
    return out


def format_notes(entries, pid=None, stats=None, group=False, disclosure=False):
    entries = _visible_entries(entries, stats=stats, group=group,
                               enabled=disclosure, pid=pid)
    if not entries:
        return ''
    data = card_source.load(pid=pid)['lore']
    lines = [data['header'], data['note']]
    for e in entries:
        line = '- ' + e['text']
        if e.get('anchor'):
            line += ' Key line:「%s」' % e['anchor']
        if e.get('examples'):
            line += ' Voice examples:' + ' / '.join(e['examples'])
        lines.append(line)
    return '\n'.join(lines)


def block(message, prev_reply='', query=None, pid=None, stats=None, group=False,
          disclosure=False):
    try:
        return format_notes(search(message, prev_reply=prev_reply,
                                   query=query, pid=pid), pid=pid, stats=stats,
                            group=group, disclosure=disclosure)
    except Exception:
        LOG.exception('lore 检索失败，本轮不注入')
        return ''
