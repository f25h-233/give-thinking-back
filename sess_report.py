"""Read the proxy log grouped by Claude Code session.

  python sess_report.py                 list sessions with counts
  python sess_report.py <sess-prefix>   detail for one session
  python sess_report.py --json          machine-readable dump

A session id comes from the X-Claude-Code-Session-Id request header. Records
written before that was captured have sess='' and are grouped as '(unlabelled)'.
"""
import collections
import json
import os
import sys

LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.cache', 'od_proxy.jsonl')


def load():
    rows = []
    with open(LOG, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get('kind') != 'sse':
                continue
            rows.append(r)
    return rows


def outcome(r):
    st = r.get('stats') or {}
    think = (st.get('thinking_chars') or 0) > 3
    tool = (st.get('tool_uses') or 0) > 0
    if think and tool:
        return 'think+act'
    if think:
        return 'think only'
    if tool:
        return 'act only'
    return 'nothing'


def overview(rows):
    by = collections.defaultdict(list)
    for r in rows:
        by[r.get('sess') or '(unlabelled)'].append(r)
    print('%-38s %6s %6s %8s %8s  %s' % (
        'session', 'turns', 'think', 'think+act', 'fused', 'last seen'))
    for sess, grp in sorted(by.items(), key=lambda kv: -len(kv[1])):
        n = len(grp)
        think = sum(1 for r in grp if (r.get('stats') or {}).get('thinking_chars', 0) > 3)
        both = sum(1 for r in grp if outcome(r) == 'think+act')
        fused = sum(1 for r in grp if r.get('attempts') == 3
                    and (r.get('stats') or {}).get('thinking_chars', 0) <= 3)
        last = max((r.get('t') or '') for r in grp)
        print('%-38s %6d %6d %8d %8d  %s' % (
            sess[:38], n, think, both, fused, last[11:]))
    print()
    print('total sse records:', len(rows))


def detail(rows, prefix):
    grp = [r for r in rows if (r.get('sess') or '').startswith(prefix)]
    if not grp:
        print('no session starts with %r' % prefix)
        return
    grp.sort(key=lambda r: r.get('t') or '')
    print('session %s : %d turns' % (grp[0].get('sess'), len(grp)))
    c = collections.Counter(outcome(r) for r in grp)
    for k, v in c.most_common():
        print('   %-12s %d (%.0f%%)' % (k, v, 100.0 * v / len(grp)))
    print()
    print('%-10s %-5s %-4s %-4s %-10s %-8s %s' % (
        'time', 'att', 'set', 'mode', 'outcome', 'think', 'decided_by'))
    for r in grp[-40:]:
        st = r.get('stats') or {}
        print('%-10s %-5s %-4s %-4s %-10s %-8s %s' % (
            (r.get('t') or '')[11:], r.get('attempts'), r.get('nudge_set'),
            r.get('mode'), outcome(r), st.get('thinking_chars'),
            st.get('decided_by')))


if __name__ == '__main__':
    rows = load()
    if '--json' in sys.argv:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
    elif len(sys.argv) > 1:
        detail(rows, sys.argv[1])
    else:
        overview(rows)
