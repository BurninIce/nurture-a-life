# -*- coding: utf-8 -*-
"""把本地文件活委托给 dsh 执行。

分工是 Python 出意图、dsh 出执行手：一次任务起一个 headless 进程，
答案从 `--json` 的 final 事件里取。profile 固定用 nal，里面只锁了文件：
可写根只有 cwd（state/agent_scratch），联网与其余工具按 dsh 出厂保留，遥测关掉。

永不抛。失败只返回原因字符串，让调用方按 TOOL_FAIL_NOTE 那套口吻自己接话。
"""
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time

import day_clock
import rp_config as cfg
from rp_common import read_key_file

LOG = logging.getLogger('dsh')

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_LOCK = threading.Lock()
_BUDGET_PATH = os.path.join(ROOT, 'state', 'dsh_budget.json')
_LOG_PATH = os.path.join(ROOT, 'state', 'dsh_log.jsonl')
_LOG_KEEP = 300
_TEXT_CAP = 6000

# 送云端之前要挡的东西。沙箱只保证它读不到，这条保证我们根本不写进任务里。
# 自己的档案目录是唯一放开的一项：只认 state/personas/<当前角色>/ 开头的
# 相对路径，users 子目录、别的角色、密钥仍不进任务。
_PRIVATE_MARKERS = ('personas/', '.key', 'api.env')
_PERSONA_REF = re.compile(
    r'(?<![A-Za-z0-9_.\\/-])(?:state/)?personas/([^/\s]+)((?:/[^\s]*)?)', re.I)


def _current_pid():
    try:
        import persona as _persona
        return _persona.current()
    except Exception:
        return ''


def strip_persona(task, pid=''):
    """摘掉指向当前角色自己档案的引用，返回 (cleaned, reason)。

    能摘的只有 state/personas/<pid>/ 开头的相对路径；users 子目录、别的
    角色、绝对路径一律原样留下，交给后面的标记检查拒掉。
    """
    text = str(task or '').replace('\\', '/')
    pid = str(pid or '').strip().lower()
    bad = []

    def repl(m):
        who = m.group(1).lower()
        tail = (m.group(2) or '').lower()
        if not pid or who != pid:
            bad.append('persona_other')
            return m.group(0)
        if 'users/' in tail or tail.rstrip('/') == 'users':
            bad.append('persona_users')
            return m.group(0)
        return ' '

    cleaned = _PERSONA_REF.sub(repl, text)
    return cleaned, (bad[0] if bad else '')


def _opt(key, default):
    try:
        import runtime_config as rc
        val = rc.get(key, default)
        return default if val is None else val
    except Exception:
        return default


def enabled():
    """委托总开关：运行配置优先，回退代码默认（默认关）。"""
    return bool(_opt('dsh_delegate_enabled', getattr(cfg, 'DSH_DELEGATE_ENABLED', False)))


def scratch_dir():
    rel = str(_opt('dsh_scratch', getattr(cfg, 'DSH_SCRATCH', 'state/agent_scratch')))
    path = os.path.join(ROOT, *rel.replace('\\', '/').split('/'))
    os.makedirs(path, exist_ok=True)
    return path


def _exe():
    pinned = str(_opt('dsh_bin', getattr(cfg, 'DSH_BIN', '')) or '').strip()
    if pinned:
        return pinned if os.path.exists(pinned) else ''
    for name in ('dsh.cmd', 'dsh'):
        got = shutil.which(name)
        if got:
            return got
    return ''


def _api_key():
    """项目根 deepseek.key 优先，环境变量只作兜底。"""
    return (read_key_file('deepseek.key')
            or os.environ.get('DEEPSEEK_API_KEY', '').strip())


def _today():
    return day_clock.logical_today()


def _limit():
    try:
        return max(0, int(_opt('dsh_delegate_daily_max',
                               getattr(cfg, 'DSH_DELEGATE_DAILY_MAX', 0))))
    except (TypeError, ValueError):
        return int(getattr(cfg, 'DSH_DELEGATE_DAILY_MAX', 0))


def used():
    try:
        with open(_BUDGET_PATH, encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get('date') == _today():
            return int(data.get('count', 0))
    except (OSError, ValueError, TypeError):
        pass
    return 0


def _consume():
    """预扣一次委托额度。返回 (allowed, used, limit)。"""
    with _LOCK:
        count, limit = used(), _limit()
        if limit and count >= limit:
            return False, count, limit
        count += 1
        try:
            os.makedirs(os.path.dirname(_BUDGET_PATH), exist_ok=True)
            tmp = _BUDGET_PATH + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump({'date': _today(), 'count': count}, f)
            os.replace(tmp, _BUDGET_PATH)
        except OSError:
            LOG.warning('dsh budget 落盘失败，计数仅在内存内有效')
        return True, count, limit


def _leak(task, pid=''):
    cleaned, bad = strip_persona(task, pid)
    if bad:
        return bad
    low = cleaned.lower()
    for mark in _PRIVATE_MARKERS:
        if mark in low:
            return mark
    return ''


def leak_of(task, pid=None):
    """意图层复用同一道标记检查，避免各调用点自己抄一份负面清单。"""
    return _leak(str(task or ''), _current_pid() if pid is None else pid)


def limit():
    """当日委托次数上限（0=不限）。意图层据此决定要不要白跑一次判官。"""
    return _limit()


def _profile_name():
    return str(_opt('dsh_profile', getattr(cfg, 'DSH_PROFILE', 'nal')))


def _timeout_sec():
    try:
        return max(1, int(_opt('dsh_delegate_timeout_sec',
                               getattr(cfg, 'DSH_DELEGATE_TIMEOUT_SEC', 300))))
    except (TypeError, ValueError):
        return 300


def reset_budget():
    """把当日委托计数清零，上限与口径不变，只用来收口一次跑偏的测试。"""
    with _LOCK:
        try:
            os.makedirs(os.path.dirname(_BUDGET_PATH), exist_ok=True)
            tmp = _BUDGET_PATH + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump({'date': _today(), 'count': 0}, f)
            os.replace(tmp, _BUDGET_PATH)
        except OSError as e:
            return {'ok': False, 'error': str(e)[:120]}
    return {'ok': True, 'date': _today(), 'count': 0, 'limit': _limit()}


def _terminate(proc):
    """dsh.cmd 会派生 node，只杀父进程会留下还在烧额度的孤儿。"""
    try:
        import psutil
        for child in psutil.Process(proc.pid).children(recursive=True):
            try:
                child.kill()
            except OSError:
                pass
    except (ImportError, OSError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def _events(raw):
    out = []
    for line in raw.decode('utf-8', 'replace').splitlines():
        line = line.strip()
        if line.startswith('{') and line.endswith('}'):
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def _summarise(rows, elapsed, returncode, stderr):
    steps = 0
    tokens = {'input_tokens': 0, 'output_tokens': 0, 'cache_read': 0}
    final = None
    for row in rows:
        if row.get('type') == 'status' and row.get('phase') == 'step_end':
            steps += 1
            use = row.get('usage') or {}
            tokens['input_tokens'] += int(use.get('inputTokens') or 0)
            tokens['output_tokens'] += int(use.get('outputTokens') or 0)
            tokens['cache_read'] += int(use.get('cacheReadTokens') or 0)
        elif row.get('type') == 'final':
            final = row
    if final is None:
        note = stderr.decode('utf-8', 'replace').strip().splitlines()
        return dict(ok=False, text='', error=('no final event: %s' % (note[-1][:160]
                    if note else 'rc=%s' % returncode)), steps=steps, elapsed=elapsed, **tokens)
    reason = final.get('reason') or {}
    err = (reason.get('error') or {}).get('code') or ''
    text = str(final.get('text') or '').strip()
    if reason.get('kind') != 'completed' or not text:
        return dict(ok=False, text=text, error=err or ('reason=%s' % reason.get('kind')),
                    steps=steps, elapsed=elapsed, **tokens)
    return dict(ok=True, text=text, error='', steps=steps, elapsed=elapsed, **tokens)


def delegate(task, add_dirs=(), timeout=None, source='auto'):
    """跑一批本地活，返回 {ok, text, error, steps, elapsed, input_tokens, ...}。

    source 只是历史里的来源标记（面板试跑写 panel），不影响权限。
    """
    got = _delegate(task, add_dirs=add_dirs, timeout=timeout)
    try:
        _append_log(task, got, source)
    except Exception as e:  # noqa: BLE001
        LOG.warning('委托历史落盘失败：%s', e)
    return got


def _delegate(task, add_dirs=(), timeout=None):
    if not enabled():
        return {'ok': False, 'text': '', 'error': 'disabled', 'steps': 0, 'elapsed': 0.0,
                'input_tokens': 0, 'output_tokens': 0, 'cache_read': 0}
    body = str(task or '').strip()
    if len(body) < 4:
        return _err('empty_task')
    leak = _leak(body, _current_pid())
    if leak:
        LOG.info('委托输入含受限内容，已拒：%s', leak)
        return _err('private_input:%s' % leak)
    exe = _exe()
    if not exe:
        return _err('dsh_not_found')
    key = _api_key()
    if not key:
        return _err('no_credential')
    allowed, count, limit = _consume()
    if not allowed:
        return _err('budget_exhausted:%d/%d' % (count, limit))

    args = [exe, '--profile', _profile_name(), '--json']
    for extra in add_dirs or ():
        args += ['--add-dir', os.path.abspath(str(extra))]
    args.append(body)

    env = dict(os.environ)
    env['DEEPSEEK_API_KEY'] = key
    flags = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    timeout = int(timeout or _timeout_sec())
    t0 = time.time()
    try:
        proc = subprocess.Popen(args, cwd=scratch_dir(), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                creationflags=flags)
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as e:
        _terminate(proc)
        stdout, stderr = e.stdout or b'', e.stderr or b''
        rows = _events(stdout)
        LOG.warning('委托超时 %ds，已终止进程树', timeout)
        return dict(_summarise(rows, time.time() - t0, -1, stderr),
                    ok=False, error='timeout:%ds' % timeout)
    except OSError as e:
        LOG.warning('委托启动失败：%s', e)
        return _err('spawn_failed:%s' % str(e)[:120])
    rows = _events(stdout)
    got = _summarise(rows, time.time() - t0, proc.returncode, stderr)
    LOG.info('委托结束 ok=%s steps=%d %.1fs in=%d out=%d',
             got['ok'], got['steps'], got['elapsed'],
             got['input_tokens'], got['output_tokens'])
    return got


def _err(reason):
    return {'ok': False, 'text': '', 'error': reason, 'steps': 0, 'elapsed': 0.0,
            'input_tokens': 0, 'output_tokens': 0, 'cache_read': 0}


# ---------------- 历史与状态（面板用） ----------------

def _rel(path):
    try:
        return os.path.relpath(path, ROOT).replace('\\', '/')
    except ValueError:
        return path


def _read_log():
    rows = []
    try:
        with open(_LOG_PATH, encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        return []
    return rows


def _append_log(task, got, source):
    body = str(task or '').strip()
    text = str(got.get('text') or '')
    row = {
        'id': '%d-%s' % (int(time.time()), secrets.token_hex(3)),
        'ts': time.time(),
        'day': _today(),
        'source': str(source or 'auto')[:16],
        'task': body[:_TEXT_CAP],
        'chars': len(text),
        'ok': bool(got.get('ok')),
        'error': str(got.get('error') or '')[:200],
        'steps': int(got.get('steps') or 0),
        'elapsed': round(float(got.get('elapsed') or 0.0), 2),
        'input_tokens': int(got.get('input_tokens') or 0),
        'output_tokens': int(got.get('output_tokens') or 0),
        'cache_read': int(got.get('cache_read') or 0),
        'text': text[:_TEXT_CAP],
        'truncated': len(text) > _TEXT_CAP or len(body) > _TEXT_CAP,
    }
    with _LOCK:
        rows = _read_log() + [row]
        rows = rows[-_LOG_KEEP:]
        os.makedirs(os.path.dirname(_LOG_PATH), exist_ok=True)
        tmp = _LOG_PATH + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            for item in rows:
                f.write(json.dumps(item, ensure_ascii=False) + '\n')
        os.replace(tmp, _LOG_PATH)


def history(limit=60):
    """最近若干次委托，新的在前；列表不带正文，正文走 detail。"""
    rows = _read_log()[::-1][:max(1, int(limit or 60))]
    out = []
    for row in rows:
        item = dict(row)
        task = item.pop('task', '')
        item.pop('text', None)
        item['preview'] = task[:140]
        item['task_chars'] = len(task)
        out.append(item)
    return out


def detail(rid):
    for row in _read_log():
        if row.get('id') == str(rid or ''):
            return row
    return {}


def delete(rows):
    ids = {str(i) for i in (rows or ()) if i}
    if not ids:
        return {'ok': False, 'error': '没有指定条目'}
    before = _read_log()
    kept = [r for r in before if r.get('id') not in ids]
    _write_log(kept)
    return {'ok': True, 'removed': len(before) - len(kept), 'left': len(kept)}


def _write_log(rows):
    with _LOCK:
        os.makedirs(os.path.dirname(_LOG_PATH), exist_ok=True)
        tmp = _LOG_PATH + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + '\n')
        os.replace(tmp, _LOG_PATH)


def clear_history():
    rows = _read_log()
    if not rows:
        return {'ok': True, 'cleared': 0, 'backup': ''}
    stamp = time.strftime('%Y%m%d-%H%M%S')
    backup_dir = os.path.join(ROOT, 'state', 'backups')
    os.makedirs(backup_dir, exist_ok=True)
    backup = os.path.join(backup_dir, 'dsh_log-%s.jsonl' % stamp)
    with open(backup, 'w', encoding='utf-8') as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + '\n')
    _write_log([])
    return {'ok': True, 'cleared': len(rows), 'backup': _rel(backup)}


def _key_source():
    if read_key_file('deepseek.key'):
        return 'deepseek.key'
    if os.environ.get('DEEPSEEK_API_KEY', '').strip():
        return '环境变量'
    return ''


def _profile_dir():
    home = os.environ.get('DSH_HOME') or os.path.join(os.path.expanduser('~'), '.dsh')
    return os.path.join(home, 'profiles', _profile_name())


def status():
    src = _key_source()
    today = [r for r in _read_log() if r.get('day') == _today()]
    return {
        'enabled': enabled(),
        'used': used(),
        'limit': _limit(),
        'timeout_sec': _timeout_sec(),
        'profile': _profile_name(),
        'bin': str(_opt('dsh_bin', getattr(cfg, 'DSH_BIN', '')) or ''),
        'exe': _exe(),
        'key_ready': bool(src),
        'key_source': src,
        'scratch': _rel(scratch_dir()),
        'profile_dir': _profile_dir(),
        'profile_ready': os.path.exists(os.path.join(_profile_dir(), 'cordis.patch.yml')),
        'log_count': len(_read_log()),
        'today': {
            'calls': len(today),
            'ok': sum(1 for r in today if r.get('ok')),
            'input_tokens': sum(int(r.get('input_tokens') or 0) for r in today),
            'output_tokens': sum(int(r.get('output_tokens') or 0) for r in today),
            'cache_read': sum(int(r.get('cache_read') or 0) for r in today),
        },
    }


def selfcheck():
    """只查本地前提，不发一次模型请求，所以不烧额度。"""
    st = status()
    checks = []

    def add(key, label, ok, detail_text, fix=''):
        checks.append({'key': key, 'label': label, 'ok': bool(ok),
                       'detail': detail_text, 'fix': fix})

    add('switch', '委托开关', st['enabled'],
        '已开' if st['enabled'] else '未开：delegate() 会直接返回 disabled',
        '' if st['enabled'] else '配置页 → 外部委托 → 委托 dsh 干活')
    add('exe', 'dsh 可执行文件', st['exe'], st['exe'] or '没找到',
        '' if st['exe'] else '配置页填 dsh 可执行文件的绝对路径（面板进程的 PATH 里可能没有 npm）')
    add('key', 'DeepSeek 凭据', st['key_ready'],
        ('来自 %s，只注入子进程环境' % st['key_source']) if st['key_ready'] else '读不到 key',
        '' if st['key_ready'] else '项目根放 deepseek.key，或设 DEEPSEEK_API_KEY')
    add('profile', 'dsh profile', st['profile_ready'],
        '%s/cordis.patch.yml' % st['profile_dir'] if st['profile_ready']
        else '目录里没有 cordis.patch.yml',
        '' if st['profile_ready'] else '换 profile 名等于换一套权限，先确认那份的沙箱与遥测符合预期')

    probe = os.path.join(scratch_dir(), '.panel_probe.txt')
    try:
        with open(probe, 'w', encoding='utf-8') as f:
            f.write('ok')
        os.remove(probe)
        add('scratch', '沙箱暂存区', True, _rel(probe) + ' 可写')
    except OSError as e:
        add('scratch', '沙箱暂存区', False, '写不进去：%s' % str(e)[:100],
            'dsh 的可写根就是这个 cwd，不可写则任何落盘任务都会失败')

    if st['exe']:
        ok, note = _dump_check()
        add('preset', '权限捆绑激活', ok, note,
            '' if ok else 'sandbox 与 approval 的组合不在出厂预设里，要在 profile 的 '
                          'permission.presets 里自己补一行并写 defaultPreset')
    return {'ok': all(c['ok'] for c in checks), 'checks': checks,
            'ts': time.time(), 'enabled': st['enabled']}


def _dump_check():
    """`--dump-config` 是纯本地动作：它能提前暴露没激活的插件与预设冲突。"""
    exe = _exe()
    try:
        proc = subprocess.run([exe, '--profile', _profile_name(), '--dump-config'],
                              cwd=scratch_dir(), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=90)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, '启动失败：%s' % str(e)[:120]
    out = proc.stderr.decode('utf-8', 'replace') + proc.stdout.decode('utf-8', 'replace')
    bad = [ln.strip() for ln in out.splitlines()
           if 'did not activate' in ln or 'no preset' in ln or 'error' in ln.lower()]
    if bad:
        return False, bad[0][:200]
    if proc.returncode != 0:
        tail = [ln.strip() for ln in out.splitlines() if ln.strip()]
        return False, 'rc=%s %s' % (proc.returncode, (tail[-1][:160] if tail else ''))
    return True, '插件与权限预设全部激活，无警告'
