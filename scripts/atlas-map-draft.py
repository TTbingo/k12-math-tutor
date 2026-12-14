#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""atlas-map-draft.py — 生成 / 刷新「87 技能 → atlas 节点」映射初稿。

为什么是「初稿」而不是「生成」
------------------------------
技能编目是能力粒度（"一元二次方程"），图谱是篇目粒度（"一元二次方程的解法"），
天然多对多；而且 87 条里约三分之一是思想方法/学习心理类，本来就不该绑篇目。
纯自动匹配的准确率到不了能直接上线的水准，所以本脚本只做两件事：

1. 把**全部片段命中**（技能名的每个实词片段都在同一篇里出现）的条目直接给出；
2. 其余条目给出 `candidate`（最可能的那一篇）但**不写进 `nodes`**，等人过一眼。

`reviewed: true` 的条目在重跑时原样保留——人工判断比算法贵，不能被覆盖。

用法
----
    python scripts/atlas-map-draft.py --show      # 只报告：各类计数 + 待确认清单
    python scripts/atlas-map-draft.py --write     # 写 references/atlas-map.json + .md
"""
import argparse
import io
import json
import os
import re
import sys
from collections import Counter

from _compat import setup_console

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TAX = os.path.join(ROOT, 'references', 'k12-skill-taxonomy.md')
SNAP = os.path.join(ROOT, 'references', 'atlas-graph.snapshot.json')
MAP = os.path.join(ROOT, 'references', 'atlas-map.json')
MD = os.path.join(ROOT, 'references', 'atlas-map.md')

STAGE = {'E': 'p', 'J': 'j', 'S': 's'}

# 技能名里的功能性尾巴：剥掉后剩下的才是"实质内容"
SUFFIX = ('初步认识', '初步感知', '及其运算', '的认识', '的概念', '的应用', '的意义',
          '与运算', '初步', '认识', '概念', '意义', '运算', '性质', '方法', '应用',
          '体系', '入门', '基础', '关系', '计算', '理解', '掌握')
STOP = {'初步', '认识', '概念', '性质', '意义', '方法', '应用', '基础', '关系', '计算',
        '理解', '掌握', '问题', '能力', '分析', '内容', '复习', '体系', '入门',
        '数学', '综合', '初步认识'}

# 方法/心理两类不绑篇目：绑了反而是误导
NO_NODE_DOMAIN = {'MT': 'method', 'LP': 'psych'}


def stem(s):
    changed = True
    while changed and len(s) > 2:
        changed = False
        for suf in SUFFIX:
            if s.endswith(suf) and len(s) - len(suf) >= 2:
                s = s[:-len(suf)]
                changed = True
    return s


def segments(name):
    """按虚词切片段。"的"必须留在片段里——它是词内的，"圆的几何"不能切成"圆"+"几何"。"""
    parts = re.split(r'[与和及、，,／/（）()·]+', name)
    out = []
    for p in parts:
        p = stem(p.strip())
        if len(p) >= 2 and p not in STOP:
            out.append(p)
    return out


def norm(s):
    """匹配前去掉不承载内容的虚字。

    「圆的几何」与标题「k 的几何意义」的公共片段是「的几何」——虚字跨词，
    会让两条无关内容拿到 0.75 分。去掉 的/之/其 后，「圆几何」对「k几何意义」
    只剩 2 字公共，达不到门槛。
    """
    return re.sub(r'[的之其]', '', s)


def lcs(a, b):
    if not a or not b:
        return 0
    best = 0
    prev = [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best = cur[j]
        prev = cur
    return best


def parse_taxonomy():
    rows = []
    if not os.path.exists(TAX):
        sys.stderr.write('!! 缺 %s\n' % TAX)
        raise SystemExit(2)
    for line in io.open(TAX, encoding='utf-8'):
        m = re.match(r'\|\s*([A-Z]{2}-[EJSX]-\d{2})\s*\|([^|]+)\|([^|]+)\|([^|]+)\|', line)
        if m:
            dom, st = m.group(1).split('-')[0], m.group(1).split('-')[1]
            rows.append(dict(id=m.group(1), name=m.group(2).strip(),
                             desc=m.group(3).strip(), grade=m.group(4).strip(),
                             domain=dom, stage=st))
    return rows


def match_one(row, nodes):
    segs = [norm(x) for x in segments(row['name'])]
    cand = [n for n in nodes
            if row['stage'] == 'X' or n['stage'] == STAGE.get(row['stage'])]
    tot = sum(len(s) for s in segs) or 1
    scored = []
    for n in cand:
        title = norm(n['title'])
        short = norm(n.get('short') or '')
        got, hit, in_title = 0.0, [], 0
        for s in segs:
            lt, ls = lcs(s, title), lcs(s, short)
            ft = lt / len(s) if (lt == len(s) or lt >= 3) else 0.0
            fs = ls / len(s) if (ls == len(s) or ls >= 3) else 0.0
            if not ft and not fs:
                continue
            hit.append(s)
            if ft >= 1.0:
                in_title += 1
            # 标题命中值 1 分、仅短名命中值 0.5 分：标题才是"这一篇在讲什么"
            got += len(s) * (ft + 0.5 * fs) / 1.5
        if not got:
            continue
        scored.append((round(got / tot, 3), in_title, n['ref'], n['title'], hit))
    scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
    return segs, scored


def build(rows, nodes, prev):
    old = {s['id']: s for s in (prev or {}).get('skills') or []}
    out = []
    for row in rows:
        base = dict(id=row['id'], name=row['name'], stage=row['stage'],
                    grade=row['grade'], domain=row['domain'])
        if row['domain'] in NO_NODE_DOMAIN:
            out.append(dict(base, coverage='none', nodes=[], kind=NO_NODE_DOMAIN[row['domain']],
                            note='跨学科技能，不绑定具体篇目', reviewed=True))
            continue
        if old.get(row['id'], {}).get('reviewed'):
            keep = {k: v for k, v in old[row['id']].items() if k != 'stale'}
            out.append(keep)                  # 人工结论优先，绝不被算法覆盖
            continue

        segs, scored = match_one(row, nodes)
        # 可信 = 每个片段都在标题里整段出现；只靠短名/正文命中一律降为候选
        full = [x for x in scored if x[1] == len(segs)]
        nodes_ = [x[2] for x in full][:3]
        if nodes_:
            out.append(dict(base, coverage='full', nodes=nodes_, reviewed=False,
                            confidence=full[0][0], segments=segs))
        elif scored:
            top = scored[0]
            out.append(dict(base, coverage='none', nodes=[],
                            candidate=[top[2]], reviewed=False,
                            confidence=top[0], segments=segs,
                            note='待人工确认：标题命中 %d/%d 个片段（候选仅作起点）'
                                 % (top[1], len(segs))))
        else:
            out.append(dict(base, coverage='none', nodes=[], reviewed=False,
                            confidence=0.0, segments=segs,
                            note='图谱无对应篇目（新增内容的机会）'))
    out.sort(key=lambda s: s['id'])
    return out


def write_md(m, skills):
    lines = ['---', 'title: "atlas 映射（技能 → 篇目）"',
             'generated_by: "scripts/atlas-map-draft.py --write"',
             'usage: "只读视图，改请改 atlas-map.json 后重跑，不要手改本文件"', '---', '',
             '# 87 技能 → atlas 篇目映射', '',
             '图谱版本 `%s`。本文件由脚本生成，**手改会被覆盖**。' % m['atlas_graph_version'], '',
             '## 总览', '',
             '| 状态 | 条数 |', '|:---|:---:|']
    c = Counter()
    for s in skills:
        c['待人工确认' if not s['reviewed'] and s['coverage'] == 'none' and s.get('candidate')
          else ('已映射' if s['nodes'] else ('不绑篇目' if s.get('kind') else '无对应篇目'))] += 1
    for k in ('已映射', '待人工确认', '不绑篇目', '无对应篇目'):
        lines.append('| %s | %d |' % (k, c[k]))
    lines += ['', '## 明细', '', '| 技能 | 名称 | 状态 | 篇目 |', '|:---|:---|:---|:---|']
    for s in skills:
        if s['nodes']:
            st, refs = '已映射', '<br>'.join(s['nodes'])
        elif s.get('candidate'):
            st, refs = '待确认', '候选：`%s`' % s['candidate'][0]
        elif s.get('kind'):
            st, refs = '不绑篇目', '—'
        else:
            st, refs = '无对应', '—'
        lines.append('| `%s` | %s | %s | %s |' % (s['id'], s['name'], st, refs))
    io.open(MD, 'w', encoding='utf-8', newline='').write('\n'.join(lines) + '\n')


def main(argv=None):
    setup_console()
    ap = argparse.ArgumentParser(description='生成技能→图谱映射初稿')
    ap.add_argument('--write', action='store_true', help='写 atlas-map.json 与 atlas-map.md')
    a = ap.parse_args(argv)

    if not os.path.exists(SNAP):
        sys.stderr.write('!! 缺快照 %s，先跑 query-atlas.py --sync\n' % SNAP)
        return 2
    g = json.load(io.open(SNAP, encoding='utf-8'))
    nodes = g['nodes']
    for n in nodes:
        n['_hay'] = n['title'] + '｜' + (n.get('short') or '')

    rows = parse_taxonomy()
    prev = None
    if os.path.exists(MAP):
        prev = json.load(io.open(MAP, encoding='utf-8'))
    skills = build(rows, nodes, prev)

    mapped = [s for s in skills if s['nodes']]
    pending = [s for s in skills if not s['nodes'] and s.get('candidate')]
    kind = [s for s in skills if s.get('kind')]
    empty = [s for s in skills if not s['nodes'] and not s.get('candidate') and not s.get('kind')]
    print('技能 %d 条：已映射 %d / 待确认 %d / 不绑篇目 %d / 无对应 %d'
          % (len(skills), len(mapped), len(pending), len(kind), len(empty)))
    if pending:
        print('\n待人工确认（候选已给出，确认后把 ref 填进 nodes 并置 reviewed:true）：')
        for s in pending[:20]:
            print('  %-9s %-18s → %s (%.2f)' % (s['id'], s['name'], s['candidate'][0],
                                                s['confidence']))
        if len(pending) > 20:
            print('  … 另外 %d 条见 --write 生成的 atlas-map.md' % (len(pending) - 20))

    if not a.write:
        return 0

    out = {'schema': 1, 'atlas_graph_version': g['graph_version'],
           'generated_by': 'scripts/atlas-map-draft.py',
           'note': ('`nodes` 为已确认篇目；`candidate` 为待人工确认的候选，'
                    '不进 nodes 以免误导；`reviewed:true` 的条目重跑时原样保留。'),
           'skills': skills}
    io.open(MAP, 'w', encoding='utf-8', newline='').write(
        json.dumps(out, ensure_ascii=False, indent=1, sort_keys=False) + '\n')
    write_md(out, skills)
    print('\n已写出 references/atlas-map.json 与 atlas-map.md')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
