"""按用户离线构建分段向量，聊天时只读。"""
import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

import embedding

FILE = 'recall_segments.sqlite3'


def segments(ep):
    parts = []
    for key in ('user_said', 'character_said', 'recap'):
        parts.extend(re.split('[；;\n]', str(ep.get(key) or '')))
    parts.extend(ep.get('beats') or [])
    return list(dict.fromkeys(s.strip()[:320] for s in parts
                              if isinstance(s, str) and len(s.strip()) >= 8))


def fingerprint(model, ep, parts):
    raw = json.dumps([model, ep['id'], parts], ensure_ascii=False)
    return hashlib.sha256(raw.encode()).digest()


def build(directory, episodes):
    """构建失败保留旧库。只保存摘要键与向量，索引仍应视为私有数据。"""
    model = embedding.active_model()
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as f:
        tmp = Path(f.name)
    count = 0
    try:
        with closing(sqlite3.connect(tmp)) as db, db:
            db.execute('CREATE TABLE vectors (key BLOB PRIMARY KEY, body TEXT)')
            for ep in episodes:
                parts = segments(ep)
                if not parts or ep.get('id') is None:
                    continue
                vectors = [embedding.embed(s) for s in parts]
                if not all(vectors) or model != embedding.active_model():
                    raise RuntimeError('向量服务不可用或模型已切换，请重新构建')
                db.execute('INSERT INTO vectors VALUES (?, ?)',
                           (fingerprint(model, ep, parts), json.dumps(vectors, allow_nan=False)))
                count += len(parts)
        os.replace(tmp, Path(directory) / FILE)
    finally:
        tmp.unlink(missing_ok=True)
    return count


def scores(directory, episodes, query):
    """仅对已通过召回过滤的候选打分，排除近乎逐字重复的句子。"""
    path = Path(directory) / FILE
    if not path.is_file():
        return {}
    model = embedding.active_model()
    result = {}
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            for ep in episodes:
                if ep.get('id') is None:
                    continue
                key = fingerprint(model, ep, segments(ep))
                row = db.execute('SELECT body FROM vectors WHERE key=?', (key,)).fetchone()
                if row:
                    sims = (embedding.cosine(query, v) for v in json.loads(row[0]))
                    result[ep['id']] = max((s for s in sims if math.isfinite(s) and s < .97),
                                           default=0)
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
        return {}
    return result


def main():
    import argparse
    import persona
    from memory_retrieval import eligible

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['build'])
    parser.add_argument('--persona', choices=persona.list_ids())
    args = parser.parse_args()
    root = Path(persona.state_root(args.persona))
    count = 0
    for directory in [root, *root.glob('users/*')]:
        card = directory / 'memory_card.json'
        if card.is_file():
            data = json.loads(card.read_text(encoding='utf-8'))
            count += build(directory, eligible(data))
    print('已建立分段索引，共 %d 段' % count)


if __name__ == '__main__':
    main()
