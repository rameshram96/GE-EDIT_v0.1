"""
Reuse previously designed primers on a new, slightly edited circular vector.

Input  : a .gedit project (primer list only) OR a CSV/XLSX of primers
         (one row per pair: Name, Forward, Reverse; or one row per primer:
         Primer Name, Sequence, paired by an _FP / _RP suffix).
Method : 1. every old pair is searched in the new vector, EXACT match only,
            forward on the top strand, reverse as its reverse complement,
            each primer must bind exactly one site (circular search).
         2. the pair must give a product of MIN_AMPLICON..max_amplicon bp.
         3. surviving pairs ("reused") are chained around the circle
            (>= min_overlap between neighbours, Amplicon 1 starts at base 1,
            the last amplicon closes the circle across the origin).
         4. wherever the chain has a gap, new primers are designed with
            Primer3 so they overlap both reused neighbours by >= min_overlap.
            If a gap cannot be solved, a neighbouring reused pair is dropped
            (re-designed) and the gap is widened.
         5. the usual Rule 1-5 validation is run on the final set.
PCR status / gel images / history of the old project are NOT carried over.
"""
import io
import json
import re

import primer3

from .coords import revcomp
from .control_primers import clean_sequence
from .primer_design import (MIN_AMPLICON, MAX_AMPLICON, MIN_PRIMER_LEN,
                            MAX_PRIMER_LEN, FP_ZONE_WIDTH, DEFAULT_PARAMS,
                            validate_primers, design_all_primers)

RP_ZONE_WIDTH = 80


class _ReuseFail(Exception):
    pass


# ══════════════════════════════════════════════════════════════════════════
# 1. Loading the old primer list
# ══════════════════════════════════════════════════════════════════════════
def _norm(h):
    return re.sub(r'[^a-z0-9]', '', str(h).lower())


def _role(h):
    n = _norm(h)
    if not n:
        return None
    if n in ('forward', 'fp', 'fwd', 'forwardprimer', 'forwardsequence') \
            or n.startswith('fpseq') or n.startswith('forwardprimer'):
        return 'fp'
    if n in ('reverse', 'rp', 'rev', 'reverseprimer', 'reversesequence') \
            or n.startswith('rpseq') or n.startswith('reverseprimer'):
        return 'rp'
    if n in ('ampliconname', 'name', 'pair', 'pairname', 'amplicon', 'controlname'):
        return 'name'
    if n in ('primername', 'primer', 'oligo', 'oligoname'):
        return 'pname'
    if n.startswith('sequence') or n in ('seq', 'oligosequence'):
        return 'seq'
    return None


_SUFFIX = re.compile(r'^(.+?)[_\-\. ](FP|F|FWD|FORWARD|RP|R|REV|REVERSE)$', re.I)


def _read_table(file_bytes, filename):
    import pandas as pd
    if filename.lower().endswith(('.xlsx', '.xls')):
        df = pd.read_excel(io.BytesIO(file_bytes), header=None, dtype=str)
    else:
        df = pd.read_csv(io.BytesIO(file_bytes), header=None, dtype=str, sep=None,
                         engine='python', encoding_errors='ignore')
    rows = df.fillna('').values.tolist()
    for hi, row in enumerate(rows[:6]):          # header may sit below a title row
        roles = {}
        for ci, cell in enumerate(row):
            r = _role(cell)
            if r and r not in roles:
                roles[r] = ci
        if ('fp' in roles and 'rp' in roles) or \
                ('seq' in roles and ('pname' in roles or 'name' in roles)):
            return roles, rows[hi + 1:]
    raise ValueError(
        "Could not find primer columns. Use either Name, Forward, Reverse (one row per pair) "
        "or Primer Name, Sequence (one row per primer, names ending _FP / _RP).")


def _pairs_from_table(file_bytes, filename):
    roles, rows = _read_table(file_bytes, filename)
    cell = lambda row, k: str(row[roles[k]]).strip() if k in roles and roles[k] < len(row) else ''
    pairs, warnings = [], []
    if 'fp' in roles and 'rp' in roles:
        for i, row in enumerate(rows, 1):
            fp, rp = clean_sequence(cell(row, 'fp')), clean_sequence(cell(row, 'rp'))
            if not fp and not rp:
                continue
            name = cell(row, 'name') or cell(row, 'pname') or f"Pair_{i}"
            pairs.append({'name': name, 'fp_sequence': fp, 'rp_sequence': rp,
                          'old_num': None, 'raw': None})
        return pairs, warnings
    groups = {}
    for row in rows:
        pname = cell(row, 'pname') or cell(row, 'name')
        seq = clean_sequence(cell(row, 'seq'))
        if not pname or not seq:
            continue
        m = _SUFFIX.match(pname)
        if not m:
            warnings.append(f"'{pname}': name does not end in _FP / _RP, skipped.")
            continue
        kind = 'fp' if m.group(2).upper() in ('FP', 'F', 'FWD', 'FORWARD') else 'rp'
        groups.setdefault(m.group(1), {})[kind] = seq
    for base, g in groups.items():
        if 'fp' not in g or 'rp' not in g:
            warnings.append(f"'{base}': only one primer of the pair was found, skipped.")
            continue
        pairs.append({'name': base, 'fp_sequence': g['fp'], 'rp_sequence': g['rp'],
                      'old_num': None, 'raw': None})
    return pairs, warnings


def _pairs_from_gedit(file_bytes):
    state = json.loads(file_bytes.decode('utf-8-sig'))
    primers = state.get('primers')
    if primers is None or ('project_name' not in state and not primers):
        raise ValueError("Not a valid GE-EDIT (.gedit) file.")
    top = {}
    for p in primers:                      # latest version of every amplicon
        top[p['amplicon_num']] = max(top.get(p['amplicon_num'], 0), p.get('version', 1))
    pairs = []
    for p in sorted(primers, key=lambda x: (x['amplicon_num'], x.get('amplicon_name') or '')):
        if p.get('version', 1) != top[p['amplicon_num']] or p.get('fp_sequence') == 'DESIGN_FAILED':
            continue
        pairs.append({'name': p.get('amplicon_name') or f"Amplicon_{p['amplicon_num']}",
                      'fp_sequence': clean_sequence(p.get('fp_sequence')),
                      'rp_sequence': clean_sequence(p.get('rp_sequence')),
                      'old_num': p['amplicon_num'], 'raw': p})
    return pairs, []


def load_pairs(file_bytes, filename):
    """Returns (pairs, warnings). Pair = {name, fp_sequence, rp_sequence, old_num, raw}."""
    fn = (filename or '').lower()
    if fn.endswith(('.gedit', '.json')):
        return _pairs_from_gedit(file_bytes)
    return _pairs_from_table(file_bytes, filename or 'primers.csv')


# ══════════════════════════════════════════════════════════════════════════
# 2. Exact-match search on the circular vector
# ══════════════════════════════════════════════════════════════════════════
def _sites(ext, pat, L):
    """0-based start positions (< L) of `pat` in the circular vector (ext = seq + wrap pad)."""
    out, i = [], ext.find(pat)
    while i != -1 and i < L:
        out.append(i)
        i = ext.find(pat, i + 1)
    return out


def _match_pair(pair, L, ext, max_amp):
    fp, rp = pair['fp_sequence'], pair['rp_sequence']
    if not fp or not rp:
        return {'ok': False, 'reason': 'Forward or reverse sequence is empty.'}
    bad = sorted((set(fp) | set(rp)) - set('ACGT'))
    if bad:
        return {'ok': False, 'reason': f"Invalid characters ({', '.join(bad)}); only A, C, G, T allowed."}
    for lab, s in (('Forward', fp), ('Reverse', rp)):
        if not (MIN_PRIMER_LEN <= len(s) <= MAX_PRIMER_LEN):
            return {'ok': False, 'reason': f"{lab} primer is {len(s)} nt (protocol allows "
                                           f"{MIN_PRIMER_LEN}-{MAX_PRIMER_LEN} nt)."}
    f_top, f_bot = _sites(ext, fp, L), _sites(ext, revcomp(fp), L)
    if not f_top and not f_bot:
        return {'ok': False, 'reason': 'Forward primer: no exact match in the new vector (site edited or deleted).'}
    if len(f_top) + len(f_bot) > 1 or f_bot:
        return {'ok': False, 'reason': f"Forward primer binds {len(f_top) + len(f_bot)} sites "
                                       "(or only the wrong strand); not unique."}
    r_bot, r_top = _sites(ext, revcomp(rp), L), _sites(ext, rp, L)
    if not r_bot and not r_top:
        return {'ok': False, 'reason': 'Reverse primer: no exact match in the new vector (site edited or deleted).'}
    if len(r_top) + len(r_bot) > 1 or r_top:
        return {'ok': False, 'reason': f"Reverse primer binds {len(r_top) + len(r_bot)} sites "
                                       "(or only the wrong strand); not unique."}
    s, rs = f_top[0], r_bot[0]
    e = rs + len(rp) if rs >= s else rs + len(rp) + L
    prod = e - s
    if not (MIN_AMPLICON <= prod <= max_amp):
        return {'ok': False, 'reason': f"Pair now gives a {prod} bp product "
                                       f"(allowed {MIN_AMPLICON}-{max_amp} bp)."}
    return {'ok': True, 'start': s, 'end': e, 'length': prod}


# ══════════════════════════════════════════════════════════════════════════
# 3. Records
# ══════════════════════════════════════════════════════════════════════════
def _gc(seq):
    return round((seq.count('G') + seq.count('C')) / len(seq) * 100, 1) if seq else 0


def _reused_record(pair, m, params, L):
    raw = pair.get('raw') or {}
    mv = params.get('PRIMER_SALT_MONOVALENT', 50.0)
    dna = params.get('PRIMER_DNA_CONC', 50.0)

    def tm(s):
        return round(primer3.calc_tm(s, mv_conc=mv, dv_conc=0.0, dntp_conc=0.0, dna_conc=dna), 2)

    def hp(s):
        try:
            return round(primer3.calc_hairpin(s, mv_conc=mv, dv_conc=0.0, dntp_conc=0.0,
                                              dna_conc=dna).tm, 2)
        except Exception:
            return 0

    fp, rp = pair['fp_sequence'], pair['rp_sequence']
    rec = {
        'amplicon_num': 0, 'fp_sequence': fp, 'rp_sequence': rp,
        'fp_length': len(fp), 'rp_length': len(rp),
        'fp_tm': tm(fp), 'rp_tm': tm(rp), 'fp_gc': _gc(fp), 'rp_gc': _gc(rp),
        'fp_hairpin_tm': hp(fp), 'rp_hairpin_tm': hp(rp),
        'fp_end_stability': raw.get('fp_end_stability') or 0,
        'rp_end_stability': raw.get('rp_end_stability') or 0,
        'fp_penalty': raw.get('fp_penalty') or 0, 'rp_penalty': raw.get('rp_penalty') or 0,
        'pair_penalty': raw.get('pair_penalty') or 0,
        'fp_self_any': raw.get('fp_self_any') or 0, 'fp_self_end': raw.get('fp_self_end') or 0,
        'rp_self_any': raw.get('rp_self_any') or 0, 'rp_self_end': raw.get('rp_self_end') or 0,
        'amplicon_start': m['start'], 'amplicon_end': m['end'], 'amplicon_length': m['length'],
        'overlap_next': 0, 'overlap_prev': 0, 'wraps_origin': False, 'circular_overlap': 0,
        'amplicon_name': pair['name'], 'version': 1, 'status': 'Pending', 'violations': [],
        'origin': 'reused',
    }
    lo, hi = params.get('PRIMER_MIN_TM'), params.get('PRIMER_MAX_TM')
    if lo is not None and hi is not None:
        out = [f"{k} Tm {rec[k.lower() + '_tm']}" for k in ('FP', 'RP')
               if not (lo <= rec[k.lower() + '_tm'] <= hi)]
        if out:
            rec['reuse_warning'] = '; '.join(out) + f" outside {lo}-{hi} °C"
    return rec


def _record_from_primer3(res, i, w_s, max_amp):
    product = res.get(f'PRIMER_PAIR_{i}_PRODUCT_SIZE', 0)
    if product > max_amp or product < MIN_AMPLICON:
        return None
    fp = res.get(f'PRIMER_LEFT_{i}_SEQUENCE', '')
    rp = res.get(f'PRIMER_RIGHT_{i}_SEQUENCE', '')
    if not (MIN_PRIMER_LEN <= len(fp) <= MAX_PRIMER_LEN and MIN_PRIMER_LEN <= len(rp) <= MAX_PRIMER_LEN):
        return None
    lp, rpos = res.get(f'PRIMER_LEFT_{i}', [0, 0]), res.get(f'PRIMER_RIGHT_{i}', [0, 0])
    g = lambda k, d=2: round(res.get(k, 0), d)
    return {
        'amplicon_num': 0, 'fp_sequence': fp, 'rp_sequence': rp,
        'fp_length': len(fp), 'rp_length': len(rp),
        'fp_tm': g(f'PRIMER_LEFT_{i}_TM'), 'rp_tm': g(f'PRIMER_RIGHT_{i}_TM'),
        'fp_gc': g(f'PRIMER_LEFT_{i}_GC_PERCENT', 1), 'rp_gc': g(f'PRIMER_RIGHT_{i}_GC_PERCENT', 1),
        'fp_hairpin_tm': g(f'PRIMER_LEFT_{i}_HAIRPIN_TH'), 'rp_hairpin_tm': g(f'PRIMER_RIGHT_{i}_HAIRPIN_TH'),
        'fp_end_stability': g(f'PRIMER_LEFT_{i}_END_STABILITY'), 'rp_end_stability': g(f'PRIMER_RIGHT_{i}_END_STABILITY'),
        'fp_penalty': g(f'PRIMER_LEFT_{i}_PENALTY', 4), 'rp_penalty': g(f'PRIMER_RIGHT_{i}_PENALTY', 4),
        'pair_penalty': g(f'PRIMER_PAIR_{i}_PENALTY', 4),
        'fp_self_any': g(f'PRIMER_LEFT_{i}_SELF_ANY_TH'), 'fp_self_end': g(f'PRIMER_LEFT_{i}_SELF_END_TH'),
        'rp_self_any': g(f'PRIMER_RIGHT_{i}_SELF_ANY_TH'), 'rp_self_end': g(f'PRIMER_RIGHT_{i}_SELF_END_TH'),
        'amplicon_start': w_s + lp[0], 'amplicon_end': w_s + rpos[0] + 1, 'amplicon_length': product,
        'overlap_next': 0, 'overlap_prev': 0, 'wraps_origin': False, 'circular_overlap': 0,
        'amplicon_name': '', 'version': 1, 'status': 'Pending', 'violations': [],
        'origin': 'new',
    }


# ══════════════════════════════════════════════════════════════════════════
# 4. Designing new amplicons to bridge a gap
# ══════════════════════════════════════════════════════════════════════════
def _make_ctx(sequence, max_amp, min_ov, params):
    L = len(sequence)
    return {'L': L, 'ext': sequence * (3 + 2000 // L), 'max_amp': max_amp,
            'min_ov': min_ov, 'params': params}


def _pairs(ctx, force, fp_reg, rp_lo, rp_hi, accept):
    """Primer3 with exact FP / RP regions (absolute coordinates on the extended vector)."""
    ext, w_s = ctx['ext'], fp_reg[0]
    if rp_hi > len(ext) or rp_hi - rp_lo < MIN_PRIMER_LEN:
        return None
    seq_args = {'SEQUENCE_ID': 'reuse_fill', 'SEQUENCE_TEMPLATE': ext[w_s:rp_hi],
                'SEQUENCE_PRIMER_PAIR_OK_REGION_LIST':
                    [[0, fp_reg[1], rp_lo - w_s, rp_hi - rp_lo]]}
    if force:
        seq_args['SEQUENCE_FORCE_LEFT_START'] = 0
    g = dict(ctx['params'])
    g['PRIMER_PRODUCT_SIZE_RANGE'] = [[MIN_AMPLICON, ctx['max_amp']]]
    try:
        res = primer3.design_primers(seq_args, g)
    except Exception:
        return None
    for i in range(res.get('PRIMER_PAIR_NUM_RETURNED', 0)):
        rec = _record_from_primer3(res, i, w_s, ctx['max_amp'])
        if rec and accept(rec):
            return rec
    return None


def _fill(ctx, cur_end, T, forced):
    """
    New amplicon(s) starting after a chain ending at `cur_end` (or from base 1 when
    `forced`) and reaching at least extended coordinate T (= next anchor start + min
    overlap). Every new amplicon overlaps its predecessor by >= min_ov. None on failure.
    """
    mo, mx, L = ctx['min_ov'], ctx['max_amp'], ctx['L']
    out, end = [], cur_end
    for _ in range(12):
        first = forced and not out
        if first:
            # Rule 1: FP at base 1. Try forced start, then start <= 2, then (flagged) <= 60.
            variants = [(True, 0, 0, MAX_PRIMER_LEN), (False, 0, 1, MAX_PRIMER_LEN + 1),
                        (False, 0, 60, 60 + MAX_PRIMER_LEN)]
        else:
            b0 = end - mo                    # latest allowed FP start
            a0 = max(1, b0 - FP_ZONE_WIDTH)
            variants = [(False, a0, b0, (b0 - a0) + MIN_PRIMER_LEN)]
        rec = None
        for force, a, b, fp_len in variants:
            fp_reg = (a if not first else 0, fp_len)
            fp_ok = (lambda r, a=a, b=b: a <= r['amplicon_start'] <= b)
            if T - a <= mx:                  # can finish in one amplicon
                lo = T - MIN_PRIMER_LEN
                for hi in (T - MIN_PRIMER_LEN + RP_ZONE_WIDTH, a + mx):
                    hi = min(hi, a + mx)
                    rec = _pairs(ctx, force, fp_reg, lo, hi,
                                 lambda r: fp_ok(r) and r['amplicon_end'] >= T)
                    if rec:
                        break
            if rec is None:                  # take a full-length step and continue
                hi = a + mx
                prev = end or 0
                rec = _pairs(ctx, force, fp_reg, hi - RP_ZONE_WIDTH, hi,
                             lambda r: fp_ok(r) and r['amplicon_end'] > prev + 100
                             and (r['amplicon_end'] <= L or r['amplicon_end'] >= L + mo))
            if rec:
                break
        if rec is None:
            return None
        out.append(rec)
        end = rec['amplicon_end']
        if end >= T:
            return out
    return None


# ══════════════════════════════════════════════════════════════════════════
# 5. Chaining reused amplicons + filling gaps
# ══════════════════════════════════════════════════════════════════════════
def _assemble(ctx, anchors):
    L, mo = ctx['L'], ctx['min_ov']
    pool = sorted(anchors, key=lambda r: (r['amplicon_start'], -r['amplicon_end']))
    chain, widened, flip = [], set(), False
    for _ in range(4 * len(pool) + 50):
        if chain and chain[-1]['amplicon_end'] >= L + mo:
            return chain, widened
        if not chain:                                           # Rule 1: start at base 1
            c0 = [r for r in pool if r['amplicon_start'] == 0]
            if c0:
                chain.append(max(c0, key=lambda r: r['amplicon_end']))
                continue
            right = next((r for r in pool if r['amplicon_start'] > 0), None)
            if right is None:
                raise _ReuseFail("no reused amplicon is usable as an anchor")
            new = _fill(ctx, None, right['amplicon_start'] + mo, True)
            if new is None:
                widened.add(right['_pair'])
                pool.remove(right)
                continue
            chain = new
            continue
        cur = chain[-1]
        link = [r for r in pool if cur['amplicon_start'] < r['amplicon_start'] <= cur['amplicon_end'] - mo
                and r['amplicon_end'] > cur['amplicon_end']]
        if link:
            chain.append(max(link, key=lambda r: r['amplicon_end']))
            continue
        right = next((r for r in pool if r['amplicon_start'] > cur['amplicon_end'] - mo), None)
        T = right['amplicon_start'] + mo if right else L + mo
        new = _fill(ctx, cur['amplicon_end'], T, False)
        if new is not None:
            chain.extend(new)
            continue
        # gap could not be bridged: widen it by giving up a reused neighbour
        can_pop = cur.get('origin') == 'reused'
        if can_pop and (flip or right is None):
            widened.add(cur['_pair'])
            chain.pop()
            pool.remove(cur)
        elif right is not None:
            widened.add(right['_pair'])
            pool.remove(right)
        else:
            raise _ReuseFail("could not close the circle with new primers")
        flip = not flip
    raise _ReuseFail("assembly did not converge")


# ══════════════════════════════════════════════════════════════════════════
# 6. Public entry point
# ══════════════════════════════════════════════════════════════════════════
def design_with_reuse(sequence, file_bytes, filename, max_amplicon=MAX_AMPLICON,
                      min_overlap=50, params=None):
    """
    Returns (primers, violations, reuse_report). `primers` has the same shape as
    design_all_primers() plus 'source' ('reused' | 'new') and 'reused_from'.
    """
    params = dict(params) if params else DEFAULT_PARAMS.copy()
    sequence = sequence.upper()
    L = len(sequence)
    if L < 2 * MIN_AMPLICON:
        raise ValueError("Vector is too short for overlapping amplicon design.")
    pairs, warnings = load_pairs(file_bytes, filename)
    if not pairs:
        raise ValueError("No primer pairs found in the uploaded file.")

    ext_m = sequence + sequence[:MAX_PRIMER_LEN]
    infos, anchors = [], []
    for idx, pair in enumerate(pairs):
        m = _match_pair(pair, L, ext_m, max_amplicon)
        infos.append({'pair': pair, 'ok': m['ok'], 'reason': m.get('reason', ''), 'match': m})
        if m['ok']:
            rec = _reused_record(pair, m, params, L)
            rec['_pair'] = idx
            anchors.append(rec)

    ctx = _make_ctx(sequence, max_amplicon, min_overlap, params)
    fallback = None
    try:
        if not anchors:
            raise _ReuseFail("none of the old primer pairs matched the new vector exactly")
        chain, widened = _assemble(ctx, anchors)
    except _ReuseFail as e:
        fallback = str(e)
        chain, widened = [], set()

    if fallback:                                    # full fresh design, nothing reused
        chain, _ = design_all_primers(sequence, max_amplicon, min_overlap, params)
        for p in chain:
            p['source'], p['reused_from'] = 'new', ''
        violations = [v for p in chain for v in p.get('violations', [])]
        rows = [{'old_name': i['pair']['name'], 'fp': i['pair']['fp_sequence'],
                 'rp': i['pair']['rp_sequence'],
                 'result': 'Not reused', 'detail': i['reason'] or 'Fallback to full redesign.',
                 'new_num': None} for i in infos]
        return chain, violations, {
            'rows': rows, 'n_old': len(pairs), 'n_reused': 0, 'n_new': len(chain),
            'n_total': len(chain), 'fallback': True, 'warnings': warnings,
            'message': f"Reuse was not possible ({fallback}); a complete new design was made instead."}

    # ── numbering & names ────────────────────────────────────────────────
    all_names = {i['pair']['name'] for i in infos}
    n_next = max([int(m.group(1)) for nm in all_names
                  for m in [re.fullmatch(r'Amplicon_(\d+)', nm, re.I)] if m] + [0]) + 1
    used = set()
    for k, p in enumerate(chain, 1):
        p['amplicon_num'] = k
        if p['origin'] == 'reused':
            nm = infos[p['_pair']]['pair']['name']
            while nm in used:
                nm += '_dup'
            p['source'] = 'reused'
            p['reused_from'] = infos[p['_pair']]['pair']['name']
        else:
            while f"Amplicon_{n_next}" in all_names or f"Amplicon_{n_next}" in used:
                n_next += 1
            nm = f"Amplicon_{n_next}"
            p['source'], p['reused_from'] = 'new', ''
        p['amplicon_name'] = nm
        used.add(nm)

    # ── wrap / overlaps ──────────────────────────────────────────────────
    first, last = chain[0], chain[-1]
    for p in chain:
        p['wraps_origin'] = p['amplicon_end'] > L
    circ = min(last['amplicon_end'] - L, first['amplicon_end']) if last['amplicon_end'] > L else 0
    last['circular_overlap'] = max(circ, 0)
    first['overlap_prev'] = circ if circ > 0 else None
    last['overlap_next'] = circ if circ > 0 else None
    for cu, nx in zip(chain, chain[1:]):
        ov = cu['amplicon_end'] - nx['amplicon_start']
        cu['overlap_next'], nx['overlap_prev'] = ov, ov

    for cu, nx in zip(chain, chain[1:]):
        if cu['overlap_next'] < min_overlap:
            cu['status'] = 'Overlap Violation'
            cu['violations'].append(f"Rule 3 ❌ Downstream overlap = {cu['overlap_next']} bp "
                                    f"(minimum {min_overlap} bp) — redesign required")
    if not (last['wraps_origin'] and last['circular_overlap'] >= min_overlap):
        last['status'] = 'Overlap Violation'
        last['violations'].append("Rule 5 ❌ Circular overlap with Amplicon 1 across the origin "
                                  f"= {last['circular_overlap']} bp (minimum {min_overlap} bp)")
    violations = validate_primers(chain, min_overlap, max_amplicon)
    for p in chain:
        p['violations'] = p.get('violations', []) + [
            v for v in violations if f"Amplicon {p['amplicon_num']}" in v]

    # ── report ───────────────────────────────────────────────────────────
    pos = {p['_pair']: p for p in chain if p['origin'] == 'reused'}
    rows = []
    for idx, inf in enumerate(infos):
        pr = inf['pair']
        if idx in pos:
            p = pos[idx]
            detail = f"Kept unchanged as Amplicon {p['amplicon_num']} ({p['amplicon_start'] + 1}-" \
                     f"{p['amplicon_end'] if p['amplicon_end'] <= L else str(L) + ', 1-' + str(p['amplicon_end'] - L)})."
            old_len = (pr.get('raw') or {}).get('amplicon_length')
            if old_len and old_len != p['amplicon_length']:
                detail += f" Product size changed {old_len} → {p['amplicon_length']} bp: re-check by PCR."
            if p.get('reuse_warning'):
                detail += ' Note: ' + p['reuse_warning'] + '.'
            rows.append({'old_name': pr['name'], 'fp': pr['fp_sequence'], 'rp': pr['rp_sequence'],
                         'result': 'Reused', 'detail': detail, 'new_num': p['amplicon_num']})
        elif inf['ok'] and idx in widened:
            rows.append({'old_name': pr['name'], 'fp': pr['fp_sequence'], 'rp': pr['rp_sequence'],
                         'result': 'Re-designed',
                         'detail': 'Primers still match, but the neighbouring gap could not be bridged '
                                   'without redesigning this amplicon too.', 'new_num': None})
        elif inf['ok']:
            rows.append({'old_name': pr['name'], 'fp': pr['fp_sequence'], 'rp': pr['rp_sequence'],
                         'result': 'Not needed',
                         'detail': 'Primers match, but the region is already covered by other amplicons.',
                         'new_num': None})
        else:
            rows.append({'old_name': pr['name'], 'fp': pr['fp_sequence'], 'rp': pr['rp_sequence'],
                         'result': 'Not reused', 'detail': inf['reason'], 'new_num': None})

    for p in chain:
        p.pop('_pair', None)
        p.pop('origin', None)
    n_re = sum(1 for p in chain if p['source'] == 'reused')
    return chain, violations, {
        'rows': rows, 'n_old': len(pairs), 'n_reused': n_re, 'n_new': len(chain) - n_re,
        'n_total': len(chain), 'fallback': False, 'warnings': warnings, 'message': ''}
