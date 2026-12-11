"""核对功能集合 23 页的采集/批准/索引覆盖情况。"""
import json, glob, os
from pathlib import Path
from collections import Counter

BASE = Path('D:/work/clean/workspace')
links = json.load(open('D:/work/clean/feature-set-links.json', encoding='utf-8'))

pages = []
for g in links['groups']:
    for p in g['pages']:
        pages.append({'group': g['group'], 'title': p['title'], 'slug': p['slug'], 'url': p['url']})

# 1) 索引里的 source_url -> 块数 / 章节
act = json.load(open(BASE / 'sandbox-data/active.json', encoding='utf-8'))
rows = [json.loads(l) for l in open(BASE / 'sandbox-data/releases' / act['directory'] / 'chunks.jsonl', encoding='utf-8') if l.strip()]
idx_by_url = {}
for r in rows:
    u = (r.get('source_url') or '').rstrip('/')
    idx_by_url.setdefault(u, {'n': 0, 'chap': set(), 'ids': []})
    idx_by_url[u]['n'] += 1
    idx_by_url[u]['chap'].add(r.get('chapter'))
    idx_by_url[u]['ids'].append(r['chunk_id'])

# 2) review 批准状态：按 source_url 聚合，取最新
rev_by_url = {}
for p in glob.glob(str(BASE / 'review/*.metadata.json')):
    d = json.load(open(p, encoding='utf-8'))
    u = (d.get('source_url') or '').rstrip('/')
    cs = d.get('chunks', [])
    if not cs:
        continue
    ap = sum(1 for c in cs if c.get('review_status') == 'approved')
    rec = {'file': os.path.basename(p).replace('.metadata.json', ''),
           'n': len(cs), 'approved': ap,
           'at': str((d.get('approval') or {}).get('approved_at', ''))[:19]}
    if u not in rev_by_url or rec['at'] > rev_by_url[u]['at']:
        rev_by_url[u] = rec

# 3) snapshots 采集
snap_urls = set()
for p in glob.glob(str(BASE / 'snapshots/*/capture.json')):
    try:
        c = json.load(open(p, encoding='utf-8'))
    except Exception:
        continue
    u = (c.get('url') or c.get('source_url') or '').rstrip('/')
    if u:
        snap_urls.add(u)

def norm(u):
    return (u or '').rstrip('/').replace('http://', 'https://')

print('清单页面数:', len(pages))
print()
print('%-4s %-22s %-26s %-8s %-8s %-8s' % ('#', 'title', 'slug', '采集', '批准', '索引'))
print('-' * 90)
missing = []
for i, p in enumerate(pages, 1):
    u = norm(p['url'])
    snap = any(norm(s) == u for s in snap_urls)
    rev = rev_by_url.get(u) or rev_by_url.get(u + '.html')
    idx = idx_by_url.get(u)
    idxn = idx['n'] if idx else 0
    apv = ('%d/%d' % (rev['approved'], rev['n'])) if rev else '-'
    print('%-4d %-22s %-26s %-8s %-8s %-8d' % (
        i, p['title'][:20], p['slug'][:24],
        '有' if snap else '无', apv, idxn))
    if idxn == 0:
        missing.append((p['title'], p['slug'], p['url'], snap, rev))

print()
print('=== 未进索引的页面: %d ===' % len(missing))
for t, s, u, snap, rev in missing:
    print('  %s | %s' % (t, s))
    print('     url:', u)
    print('     采集:', '有' if snap else '无', '| review:', (rev['file'] + ' ' + str(rev['approved']) + '/' + str(rev['n']) + '批准') if rev else '无')
