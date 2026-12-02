# -*- coding: utf-8 -*-
"""委托意图层：把她说的「我把 X 整理成 Y」变成一次真实的 dsh 委托。

角色模型不看工具清单、不产 tool_calls（定案见
规划2026_1126_MCP委托与自主唤醒.md 第 1 节）。她在对话里直接下吩咐，
后台文本通道的判官只把这句话重写成一句可外送的 task（她没交代时，
对方的明确请求才作兜底），再交给 dsh 执行，结果写进 outbox，
下一轮作为【你交办的事】回注。

三条口径：
    进 DeepSeek 的只有判官重写的 task，聊天原文不外送，命中负面清单就弃派。
    判官拿不准、额度用满、上一次还在跑，一律不派，也不告诉她被拒了。
    冷却与退避只放在进程内，重启后没人重新授权就不自动派活。
"""
import json
import logging
import os
import re
import threading
import time

import dsh_delegate
import persona
import rp_config as cfg
import runtime_config as rc
from rp_common import judge_llm

LOG = logging.getLogger('dsh')

_STATE_LOCK = threading.Lock()
_STATE = {'last': {}, 'inflight': False, 'fail_until': 0.0}
_SCOPES = ('off', 'private', 'all')
# 终止脚本的委托：她要跑，就必须自己给出 -Words 那句话；执行端不得替她编。
_SELF_EXIT_MARKS = ('self_exit', '终止脚本', '结束脚本', '退出脚本')
_RUN_VERBS = ('运行', '执行', '启动', '跑')
_TRIM = ' \t\r\n"\'“”「」‘’，。；：,.;:-'

# task 是唯一门禁。dsh 的 workspace-write 只限制写，读仍是全盘的，
# 所以盘符、上层目录、家目录、密钥目录这些一律不进 task；系统与服务控制
# 命令也不派，避免一句吩咐把桥接或别的进程停掉。dsh 工具本身按可信处理。
_TASK_PRIVATE_MARKS = ('.dsh', 'state/', 'credentials', 'authorization',
                       'appdata', 'system32', 'file://', '%userprofile%', '$env:')
_TRAVERSAL = re.compile(r'(?<![A-Za-z0-9])\.\.(?:[\\/]|$)')
_ABS_PATH = re.compile(
    r'(?<![A-Za-z0-9])'
    r'(?:[A-Za-z]:[\\/]|\\\\[^\\\s]+\\|%[A-Za-z_]{3,}%|\$env:|~/|file://'
    r'|/(?:etc|home|root|var|usr|bin|sbin|proc|sys|opt|mnt|media|srv|boot)(?:/|$))')
_UNSAFE_CMD = ('stop-process', 'taskkill', 'wmic', 'shutdown', 'restart-computer',
               'stop-service', 'set-service', 'start-process', 'schtasks',
               'reg add', 'reg delete', 'regedit', 'diskpart', 'bcdedit',
               'takeown', 'icacls', 'netsh', 'net user', 'set-executionpolicy',
               'invoke-expression', 'danger-full-access', 'sandbox_permissions',
               '--add-dir')


# 测试注入点：非空时忽略 persona/state 目录
_OUTBOX_OVERRIDE = ''


def _opt(key, default):
    try:
        val = rc.get(key, default)
        return default if val is None else val
    except Exception:
        return default


def scope():
    """派发范围：off 不派，private 只私聊，all 群聊也算。"""
    val = str(_opt('dsh_intent_scope',
                   getattr(cfg, 'DELEGATE_INTENT_SCOPE', 'off')) or 'off')
    val = val.strip().lower()
    return val if val in _SCOPES else 'off'


def min_gap():
    try:
        return max(0, int(_opt('dsh_intent_min_gap',
                               getattr(cfg, 'DELEGATE_INTENT_MIN_GAP', 900))))
    except (TypeError, ValueError):
        return int(getattr(cfg, 'DELEGATE_INTENT_MIN_GAP', 900))


def ready():
    """意图层是否可用：委托总开关开着，且派发范围不是 off。"""
    return bool(dsh_delegate.enabled()) and scope() != 'off'


def allows(is_group):
    """意图层要不要管这一轮。委托总开关关着时，范围再开也不派。"""
    if not ready():
        return False
    return scope() == 'all' or not is_group


def capability_note():
    """能力说明：只要意图层开着就每轮带一句，关着时零字符。"""
    return cfg.DELEGATE_CAP_NOTE if ready() else ''


def status_note():
    """正在办、还没有回执时的事实：这一轮她手上确实没有产物。"""
    if not ready():
        return ''
    with _STATE_LOCK:
        busy = bool(_STATE['inflight'])
    return '你交代出去的事还在办，回执还没回来，这一轮你手上没有它的产物。' if busy else ''


_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _scratch_root():
    rel = str(_opt('dsh_scratch', 'state/agent_scratch') or 'state/agent_scratch')
    rel = rel.replace('\\', '/')
    if os.path.isabs(rel):
        return os.path.normpath(rel)
    return os.path.join(_ROOT, *rel.split('/'))


def _scrub(text):
    """回执里的绝对路径换成「暂存区」，别让她在对话里复述内部目录结构。"""
    s = str(text or '')
    scratch = ''
    try:
        scratch = _scratch_root()
    except Exception:
        pass
    marks = []
    if scratch:
        marks.append((scratch, '暂存区'))
        marks.append((scratch.replace('\\', '/'), '暂存区'))
    marks.append((_ROOT, ''))
    marks.append((_ROOT.replace('\\', '/'), ''))
    for old, new in sorted(marks, key=lambda p: len(p[0]), reverse=True):
        if old:
            s = s.replace(old, new)
    s = s.replace('state/agent_scratch', '暂存区')
    s = s.replace('state\\agent_scratch', '暂存区')
    s = re.sub(r'暂存区[\\/]+', '暂存区/', s)
    s = re.sub(r'(^|[\s（(：:])[\\/]+', r'\1', s)
    return s


def outbox_path(pid=None):
    return _OUTBOX_OVERRIDE or os.path.join(persona.state_root(pid),
                                            'delegate_outbox.json')


def _read_outbox(pid=None):
    try:
        with open(outbox_path(pid), encoding='utf-8') as f:
            rows = json.load(f)
        return rows if isinstance(rows, list) else []
    except (OSError, ValueError):
        return []


def _write_outbox(rows, pid=None):
    rows = list(rows)[-int(getattr(cfg, 'DELEGATE_OUTBOX_KEEP', 8)):]
    path = outbox_path(pid)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(rows, f, ensure_ascii=False)
    os.replace(tmp, path)


def _push(pid, key, task, got):
    """只记结果，正文按注入上限截断。"""
    text = _scrub(got.get('text')).strip()
    row = {'ts': time.time(), 'scope': key, 'task': task[:300],
           'ok': bool(got.get('ok')), 'text': text[:600],
           'error': str(got.get('error') or '')[:120],
           'steps': int(got.get('steps') or 0),
           'elapsed': round(float(got.get('elapsed') or 0.0), 1)}
    with _STATE_LOCK:
        _write_outbox(_read_outbox(pid) + [row], pid)
    return row


def take_block(limit=2):
    """取走待回收的结果拼成注入块；取走即清，同一结果不会播两次。"""
    with _STATE_LOCK:
        rows = _read_outbox()
        if not rows:
            return ''
        picked, rest = rows[-int(limit):], rows[:-int(limit)]
        _write_outbox(rest)
    if not picked:
        return ''
    lines = []
    for row in picked:
        head = '· 你交代的：%s' % (row.get('task') or '').replace('\n', ' ')
        if row.get('ok'):
            lines.append('%s\n  办完了：%s' % (head, _scrub(row.get('text')).strip()))
        else:
            lines.append('%s\n  没办成（%s）' % (head, _scrub(row.get('error')) or '未记录原因'))
    return '%s\n%s\n%s' % (cfg.DELEGATE_RESULT_HEADER, '\n'.join(lines),
                           cfg.DELEGATE_RESULT_NOTE)


def _json(raw):
    m = re.search(r'\{.*\}', str(raw or ''), re.S)
    if not m:
        return {}
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else {}
    except ValueError:
        return {}


def _watched_uids(msg):
    """本轮说话人的 QQ 号最容易被判官顺手写进 task，单独挡一道。"""
    ids = [str(getattr(msg, 'uid', '') or ''), str(getattr(cfg, 'QQ_SELF_ID', '') or '')]
    ids += [str(i) for i in (getattr(cfg, 'QQ_ADMIN', []) or [])]
    return [i for i in ids if len(i) >= 5]


def _self_exit_run_without_words(task):
    """委托是要跑终止脚本却没带上她自己的话；只读代码不算。"""
    t = str(task or '')
    if not any(m in t for m in _SELF_EXIT_MARKS):
        return False
    if not any(v in t for v in _RUN_VERBS):
        return False
    tail = t.split('-Words', 1)[1] if '-Words' in t else ''
    return not tail.strip(_TRIM)


def _unsafe_task(task, pid=''):
    """task 层的确定性拒收：不指望判官每次都听话。"""
    t, bad = dsh_delegate.strip_persona(task, pid)
    if bad:
        return bad
    low = t.lower()
    for mark in _TASK_PRIVATE_MARKS:
        if mark in low:
            return 'unsafe_path:%s' % mark
    if _TRAVERSAL.search(t) or _ABS_PATH.search(t):
        return 'unsafe_path'
    for mark in _UNSAFE_CMD:
        if mark in low:
            return 'unsafe_command:%s' % mark
    if re.search(r'https?://[^/\s@]+@', t, re.I):
        return 'unsafe_url'
    return ''


def _task_of(msg, reply):
    cap = int(getattr(cfg, 'DELEGATE_TASK_MAX_CHARS', 400))
    pid = persona.current()
    raw = judge_llm(cfg.DELEGATE_INTENT_PROMPT.format(
        user=str(getattr(msg, 'text', '') or '')[:500],
        reply=str(reply or '')[:500], pid=pid), target='aux', max_tokens=260)
    obj = _json(raw)
    task = str(obj.get('task') or '').strip()
    # 判官常把它看到的示例占位符原样抄进 task，换成当前角色的实际目录名
    for ph in ('<角色>', '<角色名>', '<当前角色>', '<pid>'):
        task = task.replace(ph, pid)
    if not task:
        return '', 'no_task'
    if re.search(r'<[^<>\s]{1,12}>', task):
        return '', 'placeholder'
    if len(task) > cap:
        return '', 'too_long'
    leak = dsh_delegate.leak_of(task, pid)
    if leak:
        return '', 'private_input:%s' % leak
    for uid in _watched_uids(msg):
        if uid in task:
            return '', 'private_input:qq'
    bad = _unsafe_task(task, pid)
    if bad:
        return '', bad
    if _self_exit_run_without_words(task):
        return '', 'self_exit_no_words'
    return task, str(obj.get('why') or '')[:80]


def _run(task, key, pid):
    try:
        got = dsh_delegate.delegate(task, source='intent')
        if got.get('ok'):
            _push(pid, key, task, got)
            LOG.info('  委托办完（%s，%d 步 / %.1fs）', key,
                     got.get('steps') or 0, got.get('elapsed') or 0.0)
            return
        err = str(got.get('error') or '')
        LOG.info('  委托未成（%s）：%s', key, err)
        if err.startswith(('no_credential', 'dsh_not_found', 'exception')):
            with _STATE_LOCK:
                _STATE['fail_until'] = time.time() + int(
                    getattr(cfg, 'DELEGATE_INTENT_FAIL_SEC', 1800))
    except Exception:
        LOG.exception('委托执行失败（不影响对话）')
        with _STATE_LOCK:
            _STATE['fail_until'] = time.time() + int(
                getattr(cfg, 'DELEGATE_INTENT_FAIL_SEC', 1800))
    finally:
        with _STATE_LOCK:
            _STATE['inflight'] = False


def consider(msg, reply='', now=None):
    """回复发出后调用，判断要不要派一件活。永不抛，也不影响本轮。"""
    try:
        return _consider(msg, reply, now)
    except Exception:
        LOG.exception('委托意图判定失败（不影响对话）')
        return None


def _consider(msg, reply, now):
    if not allows(bool(getattr(msg, 'is_group', False))):
        return None
    now = time.time() if now is None else float(now)
    if getattr(msg, 'is_group', False):
        key = 'group:%s' % getattr(msg, 'gid', '')
    else:
        key = 'private:%s' % getattr(msg, 'uid', '')
    with _STATE_LOCK:
        if _STATE['inflight']:
            return None
        if now < _STATE['fail_until']:
            return None
        if now - _STATE['last'].get(key, 0.0) < min_gap():
            return None
    cap, used = dsh_delegate.limit(), dsh_delegate.used()
    if cap and used >= cap:
        LOG.info('  委托意图跳过：今日额度已用满 %d/%d', used, cap)
        return None
    task, why = _task_of(msg, reply)
    if not task:
        if why != 'no_task':
            LOG.info('  委托意图弃派：%s', why)
        return None
    with _STATE_LOCK:
        _STATE['last'][key] = now
        _STATE['inflight'] = True
    pid = persona.current()
    try:
        threading.Thread(target=_guard, args=(task, key, pid),
                         name='dsh-intent', daemon=True).start()
    except Exception:
        with _STATE_LOCK:
            _STATE['inflight'] = False
        LOG.exception('委托线程起不来')
        return None
    LOG.info('  委托意图派活（%s）：%s', key, task.replace('\n', ' ')[:40])
    return {'task': task, 'scope': key, 'why': why}


def _guard(task, key, pid):
    """线程里包一层角色上下文，切卡之后结果不会写进别人的 outbox。"""
    try:
        with persona.context(pid):
            _run(task, key, pid)
    except Exception:
        LOG.exception('委托任务线程异常')
        with _STATE_LOCK:
            _STATE['inflight'] = False


def status():
    """面板用：派发范围、上一次派发的时间、有没有在跑、攒了几条待回收。"""
    pending = len(_read_outbox())
    with _STATE_LOCK:
        return {'scope': scope(), 'min_gap': min_gap(),
                'inflight': bool(_STATE['inflight']),
                'last': dict(_STATE['last']),
                'backoff_until': _STATE['fail_until'],
                'pending': pending}
