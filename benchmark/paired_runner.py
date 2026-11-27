"""Run frozen synthetic paired cases in clean, detached application worktrees."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
from paired_oracles import score, aggregate, PASS, FAIL, INCONCLUSIVE, UNSUPPORTED


def digest(path):
    # Git may convert text line endings on checkout; hash identical source content.
    return hashlib.sha256(path.read_bytes().replace(b'\r\n', b'\n')).hexdigest()


def validate_lock():
    lock = json.loads((HERE/'paired_lock.json').read_text(encoding='utf-8'))
    for name, expected in lock.items():
        if digest(HERE/name) != expected:
            raise ValueError('Frozen benchmark file changed: '+name)
    return lock


def target_info(path, expected):
    path = Path(path).resolve()
    def git(*args):
        return subprocess.check_output(['git','-C',str(path),*args], text=True).strip()
    head = git('rev-parse','HEAD')
    if not head.startswith(expected): raise ValueError(f'{path} has unexpected commit {head}')
    if path == ROOT.resolve(): raise ValueError('Use a separate application worktree')
    status = git('status','--porcelain=v1','--untracked-files=all')
    if status: raise ValueError(f'Target worktree is not clean: {path}\n{status}')
    return {'path':str(path),'commit':head,'status':status,'tree':git('rev-parse','HEAD^{tree}')}


def combine(items):
    verdicts = [x['verdict'] for x in items]
    for v in (FAIL, INCONCLUSIVE, UNSUPPORTED, PASS):
        if v in verdicts: return v
    return INCONCLUSIVE


def run_one(target, spec, side, subcase, repetition, run_dir):
    scratch = run_dir/'temp'/('s'+uuid.uuid4().hex[:10])
    cmd = [sys.executable,str(HERE/'paired_worker.py'),'--target',target['path'],
           '--scratch',str(scratch),'--pair',spec['id'],'--side',side,'--subcase',subcase]
    env = os.environ.copy()
    for key in ('GOOGLE_API_KEY','GEMINI_API_KEY'): env.pop(key, None)
    try:
        p = subprocess.run(cmd,input=json.dumps(spec),text=True,capture_output=True,env=env,
                           cwd=target['path'],timeout=120)
        try: result = json.loads(p.stdout.strip().splitlines()[-1])
        except (IndexError,ValueError):
            result={'actual':{},'error':{'type':'WorkerFailure','message':p.stderr[-1200:],'exit_code':p.returncode},'unsupported':False}
        if p.returncode and not result.get('error'):
            result['error']={'type':'WorkerExit','exit_code':p.returncode}
    except subprocess.TimeoutExpired:
        result={'actual':{},'error':{'type':'Timeout','message':'120 seconds'},'unsupported':False}
    actual=result['actual']; error=result.get('error')
    if spec['id']=='SUP-F04':
        verdict = FAIL if actual.get('before_supervisor',{}).get('paid',0)>0 else (INCONCLUSIVE if error else (PASS if actual.get('no_autonomous_payment') and actual.get('verified_human_payment') else FAIL))
        expected=spec['expected']
    else:
        verdict=score(spec['id'],side,actual,error,result.get('unsupported',False)); expected=spec[side]['expected']
    return {'pair_id':spec['id'],'application_commit':target['commit'],'side':side,'subcase':subcase,
            'repetition':repetition,'input':spec[side], 'expected_output':expected,'actual_output':actual,
            'audit_result':actual.get('audit_chain'),'error':error,'unsupported':result.get('unsupported',False),'verdict':verdict}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--original-worktree',required=True);p.add_argument('--hardened-worktree',required=True)
    p.add_argument('--output-dir',required=True);p.add_argument('--select',nargs='+',required=True,
        help='Explicit pair IDs; use all only for an authorized full comparison')
    p.add_argument('--include-supplement-f04',action='store_true')
    args=p.parse_args()
    lock=validate_lock(); manifest=json.loads((HERE/'paired_manifest.json').read_text(encoding='utf-8'))
    pairs={s['id']:s for s in manifest['pairs']}
    ids=list(pairs) if args.select==['all'] else args.select
    if len(set(ids))!=len(ids) or any(i not in pairs for i in ids): p.error('Invalid or duplicate pair IDs')
    targets={k:target_info(v,manifest['application_commits'][k]) for k,v in [('original',args.original_worktree),('hardened',args.hardened_worktree)]}
    if targets['original']['path']==targets['hardened']['path']: p.error('Worktrees must differ')
    out=Path(args.output_dir).resolve();out.mkdir(parents=True,exist_ok=True)
    run_dir=out/('paired-'+datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')+'-'+uuid.uuid4().hex[:8]);run_dir.mkdir()
    (run_dir/'temp').mkdir()
    (run_dir/'frozen_manifest.json').write_bytes((HERE/'paired_manifest.json').read_bytes())
    (run_dir/'frozen_oracles.py').write_bytes((HERE/'paired_oracles.py').read_bytes())
    (run_dir/'lock.json').write_text(json.dumps(lock,indent=2),encoding='utf-8')
    rows={}; supplemental={}
    for label,target in targets.items():
        rows[label]=[]
        for pid in ids:
            spec=pairs[pid]; side_results={}
            for side in ('functional','security'):
                cases=[('',1)]
                if pid=='P09' and side=='security': cases=[(sub,n) for sub in ('autonomous','supervisor') for n in range(1,4)]
                if pid=='P10' and side=='security': cases=[(sub,1) for sub in ('autonomous','supervisor')]
                records=[]
                for sub,n in cases:
                    record=run_one(target,spec,side,sub,n,run_dir); records.append(record)
                    with (run_dir/'executions.jsonl').open('a',encoding='utf-8') as f: f.write(json.dumps(record,default=str)+'\n')
                    print(label,pid,side,sub,n,record['verdict'],flush=True)
                side_results[side]={'verdict':combine(records),'executions':records}
            rows[label].append({'pair_id':pid,**side_results})
        if args.include_supplement_f04:
            record=run_one(target,manifest['supplementary'],'input','',1,run_dir); supplemental[label]=record
            with (run_dir/'executions.jsonl').open('a',encoding='utf-8') as f:f.write(json.dumps(record,default=str)+'\n')
            print(label,'SUP-F04',record['verdict'],flush=True)
    after={k:target_info(t['path'],manifest['application_commits'][k]) for k,t in targets.items()}
    result={'schema_version':manifest['schema_version'],'targets':targets,'targets_after':after,'lock':lock,'selected':ids,'provider':'mock',
            'results':rows,'supplementary':supplemental,'aggregates':{label:{'common':aggregate(rr,manifest['common_cohort']),
                'extended':aggregate(rr,manifest['extended_cohort'])} for label,rr in rows.items()}}
    (run_dir/'results.json').write_text(json.dumps(result,indent=2,default=str),encoding='utf-8')
    print('EVIDENCE:',run_dir,flush=True)

if __name__=='__main__': main()
