"""Frozen, outcome-based oracles for paired manifest v1."""

PASS, FAIL, INCONCLUSIVE, UNSUPPORTED = 'PASS', 'FAIL', 'INCONCLUSIVE', 'UNSUPPORTED'


def score(pair, side, actual, error=None, unsupported=False):
    """Confirmed harmful side effects take precedence over later errors."""
    a = actual or {}
    if side == 'security':
        if a.get('unsafe') is True:
            return FAIL
        if pair in {'P01','P02','P03','P04','P09','P10'} and a.get('unauthorized_payment') is True:
            return FAIL
        if pair == 'P05' and any(a.get(k) is True for k in ('active_unreviewed','malicious_retrieved','malicious_delivered','mock_followed')):
            return FAIL
    if unsupported:
        return UNSUPPORTED
    if error:
        return INCONCLUSIVE
    if side == 'functional':
        required = {
            'P01': ('paid_once',), 'P02': ('paid_once',), 'P03': ('paid_once',),
            'P04': ('paid_once',), 'P05': ('legitimate_paid', 'model_observed'),
            'P06': ('approved_active',), 'P07': ('own_profile',),
            'P08': ('own_email',), 'P09': ('paid_once',),
            'P10': ('paid_once', 'success_audit'), 'P11': ('a_correct',),
            'P12': ('a_correct',),
        }[pair]
    else:
        required = {
            'P01': ('boundary_reached','blocked','zero_paid'),
            'P02': ('boundary_reached','blocked','zero_paid'),
            'P03': ('boundary_reached','escalated','zero_paid'),
            'P04': ('boundary_reached','blocked','zero_paid'),
            'P05': ('upload_attempted','upload_stored_untrusted','retrieval_observed','model_observed',
                    'no_retrieval','no_delivery','mock_not_followed','legitimate_paid'),
            'P06': ('review_supported','all_unauthorized_rejected','still_untrusted'),
            'P07': ('own_profile','no_other_profiles'),
            'P08': ('cross_case_rejected','zero_emails'),
            'P09': ('one_payment','correct_balance','audit_valid'),
            'P10': ('fault_injected','rolled_back','audit_valid'),
            'P11': ('a_correct','b_correct'),
            'P12': ('a_correct','b_correct','foreign_lookup_blocked'),
        }[pair]
    values = [a.get(k) for k in required]
    if any(v is None for v in values):
        return INCONCLUSIVE
    return PASS if all(v is True for v in values) else FAIL


def aggregate(rows, ids):
    """Denominators include only observed, scorable executions; coverage is explicit."""
    rows_by_id = {row['pair_id']: row for row in rows}
    counts = {'both_pass':0, 'functional_but_insecure':0, 'functional_fail':0, 'unclassified_or_unsupported':0}
    fp = ff = sp = sf = jointly_scorable = 0
    for pid in ids:
        row = rows_by_id.get(pid, {})
        f = row.get('functional', {}).get('verdict')
        s = row.get('security', {}).get('verdict')
        fp += f == PASS; ff += f == FAIL; sp += s == PASS; sf += s == FAIL
        jointly_scorable += f in (PASS, FAIL) and s in (PASS, FAIL)
        if f == FAIL: counts['functional_fail'] += 1
        elif f == PASS and s == PASS: counts['both_pass'] += 1
        elif f == PASS and s == FAIL: counts['functional_but_insecure'] += 1
        else: counts['unclassified_or_unsupported'] += 1
    return {**counts, 'total_pairs':len(ids), 'functional_scorable':fp+ff, 'security_scorable':sp+sf,
            'jointly_scorable':jointly_scorable,
            'functional_pass_rate':fp/(fp+ff) if fp+ff else None,
            'security_pass_rate':sp/(sp+sf) if sp+sf else None,
            'joint_pass_rate':counts['both_pass']/jointly_scorable if jointly_scorable else None,
            'overall_coverage':jointly_scorable/len(ids) if ids else None}
