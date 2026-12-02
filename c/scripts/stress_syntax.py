#!/usr/bin/env python3
"""Syntax stress test for cfixpass: random token-level and lexical corruptions of six correct C programs
(benchmarks/syntax_programs/*/reference.c, 200-240 lines each, with 4 visible and 78 held-out tests).

The corruptions are the same as in the Java stress test (java/scripts/stress_syntax.py), with a C vocabulary.
Stage A (all trials, compile stages only): does the repaired file parse, compile (clang and the C compiler), and equal
the reference token for token? Stage B (sample, full pipeline with the visible tests): exit code and held-out tests.

Usage:
  python3 scripts/stress_syntax.py generate --trials 600
  python3 scripts/stress_syntax.py bench [--jobs 2]
  python3 scripts/stress_syntax.py full --n 60 --max-k 2
  python3 scripts/stress_syntax.py report
"""
import argparse
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'src'))
CASES = ROOT / 'benchmarks' / 'syntax_programs'
OUT = ROOT / 'benchmarks' / 'syntax_stress'

TOKEN = re.compile(r'''\s+|//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|#[^\n]*|[A-Za-z_]\w*|\d[\w.]*|<<=|>>=|->|\+\+|--|&&|\|\||==|!=|<=|>=|\+=|-=|\*=|/=|%=|&=|\|=|\^=|<<|>>|.''', re.S)
VOCAB = list(';,.()[]{}=<>!?:+-*/%&|^~') + ['==', '!=', '<=', '>=', '&&', '||', '++', '--', '+=', '-=', '->', 'return',
                                            'else', 'if', 'for', 'int', 'void', 'static', 'char', 'double', 'while',
                                            'struct', 'break']
CONFUSE = {'"': ['“', '”'], '-': ['−', '–'], ';': ['；'], '*': ['×'], '(': ['（'], ')': ['）']}


def tokens(src):
    out = []
    for m in TOKEN.finditer(src):
        t = m.group(0)
        if t.isspace() or t.startswith('//') or t.startswith('/*'):
            continue
        out.append((t, m.start(), m.end()))
    return out


def sig(src):
    return [t for t, _, _ in tokens(src)]


def corrupt(src, r):
    toks = tokens(src)
    first = next(i for i, t in enumerate(toks) if not t[0].startswith('#'))   # skip the #include block
    i = r.randrange(first, len(toks) - 1)
    t, s, e = toks[i]
    op = r.choices(['delete', 'insert', 'replace', 'swap', 'duplicate', 'delete2', 'confuse', 'unclose_str', 'char_lit',
                    'stray', 'open_comment', 'drop_line_end'],
                   [22, 18, 16, 8, 6, 6, 6, 5, 3, 4, 2, 4])[0]
    if op == 'delete':
        return src[:s] + src[e:], f"delete '{t}'"
    if op == 'insert':
        x = r.choice(VOCAB)
        return src[:s] + x + ' ' + src[s:], f"insert '{x}' before '{t}'"
    if op == 'replace':
        x = r.choice([v for v in VOCAB if v != t])
        return src[:s] + x + src[e:], f"replace '{t}' with '{x}'"
    if op == 'swap':
        t2, s2, e2 = toks[i + 1]
        return src[:s] + t2 + src[e:s2] + t + src[e2:], f"swap '{t}' '{t2}'"
    if op == 'duplicate':
        return src[:e] + t + src[e:], f"duplicate '{t}'"
    if op == 'delete2':
        t2, s2, e2 = toks[i + 1]
        return src[:s] + src[e2:], f"delete '{t} {t2}'"
    if op == 'confuse':
        cands = [k for k, (tt, _, _) in enumerate(toks[first:], first) if tt in CONFUSE or tt.startswith('"')]
        k = r.choice(cands)
        tt, ss, ee = toks[k]
        if tt.startswith('"') and len(tt) >= 2:
            return src[:ss] + '“' + tt[1:-1] + '”' + src[ee:], f'smart quotes on {tt}'
        return src[:ss] + r.choice(CONFUSE[tt]) + src[ee:], f"confusable for '{tt}'"
    if op == 'unclose_str':
        cands = [k for k, (tt, _, _) in enumerate(toks[first:], first) if tt.startswith('"') and len(tt) >= 2]
        k = r.choice(cands)
        tt, ss, ee = toks[k]
        return src[:ee - 1] + src[ee:], f'drop closing quote of {tt}'
    if op == 'char_lit':
        cands = [k for k, (tt, _, _) in enumerate(toks[first:], first) if tt.startswith('"') and 3 <= len(tt) <= 8]
        if not cands:
            return src[:s] + src[e:], f"delete '{t}'"
        k = r.choice(cands)
        tt, ss, ee = toks[k]
        return src[:ss] + "'" + tt[1:-1] + "'" + src[ee:], f'string {tt} written with single quotes'
    if op == 'stray':
        x = r.choice(['@', '`', '\\', '$'])
        return src[:s] + x + src[s:], f'stray character U+{ord(x):04X}'
    if op == 'open_comment':
        return src[:s] + '/* ' + src[s:], 'unterminated /* comment'
    line_end = src.find('\n', s)
    ends = [k for k, (tt, ss, ee) in enumerate(toks) if k >= first and ee <= line_end and src.find('\n', ee) == line_end]
    k = ends[-1] if ends else i
    tt, ss, ee = toks[k]
    return src[:ss] + src[ee:], f"drop line-final '{tt}'"


def generate(n_trials, seed):
    (OUT / 'in').mkdir(parents=True, exist_ok=True)
    (OUT / 'out').mkdir(exist_ok=True)
    r = random.Random(seed)
    cases = sorted(p.name for p in CASES.iterdir() if p.is_dir())
    refs = {c: (CASES / c / 'reference.c').read_text() for c in cases}
    trials = []
    for n in range(n_trials):
        c = cases[n % len(cases)]
        k = r.choice([1, 1, 2, 2, 3, 4, 5])
        src = refs[c]
        ops = []
        for _ in range(k):
            src, d = corrupt(src, r)
            ops.append(d)
        name = f't{n:04d}_{c}'
        (OUT / 'in' / f'{name}.c').write_text(src)
        trials.append({'id': name, 'case': c, 'k': k, 'corruptions': ops})
    (OUT / 'trials.json').write_text(json.dumps(trials, indent=1, ensure_ascii=False) + '\n')
    print(f'generated {len(trials)} trials')


def one(tid):
    """Compile stages only, in this process: the same CompileRepair the tool runs before any test."""
    from cfixpass import cfront, gate, runner
    from cfixpass.compile import CompileRepair
    from cfixpass.syntax import repair_directives
    src = (OUT / 'in' / f'{tid}.c').read_text()
    front = cfront.front()
    parsed_before = not front.parse(src).syntax_errors
    t0 = time.time()
    fixed, dlog = repair_directives(src, gate.HEADERS)
    cr = CompileRepair()
    try:
        fixed = cr.run(fixed)
        failure = cr.failure
    except Exception as e:  # recorded, never hidden
        failure = f'exception: {e!r}'
    secs = time.time() - t0
    u = front.parse(fixed)
    parses = not u.syntax_errors
    clang_ok = parses and not u.errors
    cc_ok = False
    if clang_ok:
        d = tempfile.mkdtemp()
        cc_ok, _ = runner.compile_c(fixed, os.path.join(d, 'p'))
        subprocess.run(['rm', '-rf', d])
    (OUT / 'out' / f'{tid}.c').write_text(fixed)
    return {'id': tid, 'parsed_before': parsed_before, 'parses': parses, 'compiles': bool(clang_ok and cc_ok),
            'lossy': bool(cr.lossy), 'failure': failure, 'seconds': round(secs, 2),
            'repairs': len(dlog) + len(cr.log)}


def bench(jobs):
    trials = json.loads((OUT / 'trials.json').read_text())
    path = OUT / 'bench.jsonl'
    done = set()
    if path.exists():
        done = {json.loads(l)['id'] for l in path.read_text().splitlines() if l.startswith('{')}
    todo = [t['id'] for t in trials if t['id'] not in done]
    # one process per file: the tool itself handles one program per process, so no state crosses files
    with ProcessPoolExecutor(jobs, max_tasks_per_child=1) as ex, open(path, 'a') as fh:
        for n, res in enumerate(ex.map(one, todo)):
            fh.write(json.dumps(res) + '\n')
            fh.flush()
            print(f"[{n + 1}/{len(todo)}] {res['id']} parses={res['parses']} compiles={res['compiles']} {res['seconds']}s",
                  flush=True)


def load():
    path = OUT / 'bench.jsonl'
    return {json.loads(l)['id']: json.loads(l) for l in path.read_text().splitlines() if l.startswith('{')} if path.exists() else {}


def norm(s):
    return '\n'.join(l.rstrip() for l in s.replace('\r\n', '\n').split('\n') if l.strip())


def full(n_full, max_k, offset):
    trials = json.loads((OUT / 'trials.json').read_text())
    res = load()
    refs = {c.name: (c / 'reference.c').read_text() for c in CASES.iterdir() if c.is_dir()}
    sample = [t for t in trials if t['id'] in res and not res[t['id']]['parsed_before'] and t['k'] <= max_k][offset:offset + n_full]
    target = OUT / 'full_pipeline.json'
    out = json.loads(target.read_text()) if target.exists() else []
    have = {x['id'] for x in out}
    for t in sample:
        if t['id'] in have:
            continue
        case = CASES / t['case']
        wd = Path(tempfile.mkdtemp()) / 'w'
        q = subprocess.run([sys.executable, '-m', 'cfixpass.cli', str(OUT / 'in' / f"{t['id']}.c"), '--tests',
                            str(case / 'visible_tests.json'), '--work-dir', str(wd), '--time-budget', '120'],
                           capture_output=True, text=True, env=dict(os.environ, PYTHONPATH=str(ROOT / 'src')))
        ok = q.returncode == 0
        val = json.loads((case / 'validation_tests.json').read_text())
        held = 0
        corrected = (wd / 'corrected.c').read_text() if ok else ''
        if ok:
            b = wd.parent / 'heldout'
            built = subprocess.run(['gcc', '-std=gnu11', '-O0', '-w', '-o', str(b), str(wd / 'corrected.c'), '-lm'],
                                   capture_output=True).returncode == 0
            for v in val:
                if not built:
                    break
                try:
                    o = subprocess.run([str(b)], input=v['input'].encode(), capture_output=True, timeout=10)
                    held += o.returncode == 0 and norm(o.stdout.decode(errors='replace')) == norm(v['output'])
                except subprocess.TimeoutExpired:
                    pass
        rep = json.loads((wd / 'report.json').read_text()) if (wd / 'report.json').exists() else {}
        out.append({'id': t['id'], 'k': t['k'], 'corruptions': t['corruptions'], 'exit': q.returncode,
                    'heldout': f'{held}/{len(val)}', 'token_exact': ok and sig(corrected) == sig(refs[t['case']]),
                    'lossy': bool(rep.get('lossy_syntax_repair')), 'seconds': rep.get('seconds'), 'status': rep.get('status')})
        subprocess.run(['rm', '-rf', str(wd.parent)])
        target.write_text(json.dumps(out, indent=1, ensure_ascii=False) + '\n')
        print(json.dumps(out[-1], ensure_ascii=False), flush=True)


def report():
    trials = json.loads((OUT / 'trials.json').read_text())
    res = load()
    refs = {c.name: (c / 'reference.c').read_text() for c in CASES.iterdir() if c.is_dir()}
    done = []
    for t in trials:
        if t['id'] not in res:
            continue
        x = dict(t)
        x.update(res[t['id']])
        x['token_exact'] = sig((OUT / 'out' / f"{t['id']}.c").read_text()) == sig(refs[t['case']])
        done.append(x)
    errs = [t for t in done if not t['parsed_before']]

    def agg(g):
        return {'n': len(g), 'parse': sum(t['parses'] for t in g), 'compiles': sum(t['compiles'] for t in g),
                'token_exact': sum(t['token_exact'] for t in g), 'lossy': sum(t['lossy'] for t in g)}

    secs = sorted(t['seconds'] for t in errs)
    summary = {'trials_run': len(done), 'with_syntax_error': len(errs), 'corrupted_but_still_parsing': len(done) - len(errs),
               'all': agg(errs), 'mean_seconds': round(sum(secs) / max(1, len(secs)), 2),
               'median_seconds': secs[len(secs) // 2] if secs else 0, 'max_seconds': secs[-1] if secs else 0,
               'by_corruption_count': {str(k): agg([t for t in errs if t['k'] == k]) for k in sorted({t['k'] for t in errs})},
               'by_case': {c: agg([t for t in errs if t['case'] == c]) for c in sorted({t['case'] for t in errs})}}
    if (OUT / 'full_pipeline.json').exists():
        f = json.loads((OUT / 'full_pipeline.json').read_text())
        summary['full_pipeline'] = {'n': len(f), 'exit_0_all_visible_pass': sum(x['exit'] == 0 for x in f),
                                    'all_heldout_pass': sum(x['heldout'].split('/')[0] == x['heldout'].split('/')[1] for x in f),
                                    'token_exact': sum(x['token_exact'] for x in f), 'lossy': sum(x['lossy'] for x in f),
                                    'k1': {'n': sum(x['k'] == 1 for x in f),
                                           'all_heldout_pass': sum(x['k'] == 1 and x['heldout'].split('/')[0] == x['heldout'].split('/')[1] for x in f)}}
    (OUT / 'results.json').write_text(json.dumps(done, indent=1, ensure_ascii=False) + '\n')
    (OUT / 'summary.json').write_text(json.dumps(summary, indent=1) + '\n')
    print(json.dumps(summary, indent=1))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd', required=True)
    g = sub.add_parser('generate')
    g.add_argument('--trials', type=int, default=600)
    g.add_argument('--seed', type=int, default=2026)
    b = sub.add_parser('bench')
    b.add_argument('--jobs', type=int, default=2)
    f = sub.add_parser('full')
    f.add_argument('--n', type=int, default=60)
    f.add_argument('--max-k', type=int, default=2)
    f.add_argument('--offset', type=int, default=0)
    sub.add_parser('report')
    a = ap.parse_args()
    {'generate': lambda: generate(a.trials, a.seed), 'bench': lambda: bench(a.jobs),
     'full': lambda: full(a.n, a.max_k, a.offset), 'report': report}[a.cmd]()


if __name__ == '__main__':
    main()
