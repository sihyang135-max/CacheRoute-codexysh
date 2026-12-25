#!/usr/bin/env python3
"""Read-only review of three KVBackfill formal runs. Python 3.10+, stdlib only.
Run from the CacheRoute root: python3 scripts/kvbackfill_review.py
Or supply --root /path/to/experiment_artifacts. No network, model, or project imports.
Only compares existing predictions on logged paths. It does not simulate alternative latencies.
"""
import argparse
from collections import Counter, defaultdict
import csv
import itertools
import json
from math import ceil, isclose
from pathlib import Path
import random
from statistics import mean

F = 'kvbackfill_final'
S = 'wait_sjf_two'
ARMS = ('ordered','text_bypass','bypass_one','wait_sjf_one',S,'wait_kvbackfill','no_wait_margin',F)
DIRS = {51:'formal-uhtkt130',52:'formal-9pq2ny_v',53:'formal-v8w_mlxc'}
CELLS = [(d,4,'mixed') for d in (400,500,600,800)]+[(500,2,'mixed'),(500,8,'mixed'),(500,4,'short'),(500,4,'long')]
EXPECTED = {51:(191,689,150,666),52:(191,693,154,666),53:(192,691,149,659)}
NS = (128,512,1024,2048)

def check(test, info):
    if not test:
        raise ValueError(str(info))

def score(t, deadline):
    end = t.get('first_content_ms')
    if (t.get('error') or t.get('timeout') or 'prepare_error_ms' in t or
        'ready_failed_before_forward_ms' in t or t.get('ttft_observable') == 0 or end is None):
        return 0
    v = end-t['proxy_enqueue_ms']
    check(v >= 0,'negative time')
    return int(v<=deadline)

def profile(info):
    m = info['model']
    return (m['prep'],{int(k):v for k,v in m['by_length'].items()},
            {int(k):v for k,v in info['post_by_length'].items()})

def model_check(m):
    # Synthetic code-level test, not additional experimental observations.
    prep,cost,post=m
    n=slack=changes=text=0
    for k in range(8):
        for previous in itertools.combinations_with_replacement(NS,k):
            pending = sum(max(20,cost[i]['gate']) for i in previous)
            for i in NS:
                p = post[max((*previous,i))]
                for t in (2,3,20,50,55,59,60,100,150,200,205,210,300):
                    finish=t+pending+max(20,cost[i]['gate'])
                    for d in (400,500,600,800):
                        n+=1
                        a=max(prep,finish)+p+17.5<=d
                        b=t+pending+cost[i]['content']<=d+2
                        slack+=finish<prep
                        changes+=((a and b)!=((finish+p+17.5<=d) and b))
                        text+=int(a and not b)
    print('SYNTHETIC pending-only states',n,'slack_changes',slack,'prep_flips',changes,'B_only_blocks',text)

def decisions(r,m,why):
    prep,cost,post,fixed=m
    a = r['traces'][0]['proxy_enqueue_ms']
    deadline = r['deadline_ms']
    accepted=[]
    check(r['margin_ms']==17.5 and r['wait_ms']==5, 'guard configuration')
    for z in r['decisions']:
        why['calls']+=1
        if 'slack_A_ms' not in z:
            check(not z['allow'], 'unscored admission')
            why['not_scored']+=1
            continue
        why['scored']+=1
        j=z['seq']
        b=r['traces'][j-1]['proxy_enqueue_ms']
        i=r['lengths'][j-2]
        cursor=z['at']+z['pending_ms']
        end=cursor+max(20,cost[i]['gate'])
        p=post[max(accepted+[i])]
        sa=deadline-(max(a+prep,end)-a)-p
        sb=deadline-(cursor-b)-cost[i]['content']
        # Match the original wall-time float arithmetic even at a boundary.
        check(isclose(sa,z['slack_A_ms'],abs_tol=.002) and isclose(sb,z['slack_B_ms'],abs_tol=.002),
              ('prediction drift',r['rid'],z))
        orig=z['slack_A_ms']>=17.5 and z['slack_B_ms']>=0
        check(orig==z['allow'],'threshold drift')
        simple=a+deadline-(end+p)>=17.5 and z['slack_B_ms']>=0
        why['prep_flips']+=int(simple!=orig)
        why['fixed128_post_flips']+=int(((a+deadline-(max(a+prep,end)+fixed)>=17.5 and sb>=0)!=orig))
        why['prep_sets_max']+=int(a+prep>end)
        why['B_only_blocks']+=int(z['slack_A_ms']>=17.5 and z['slack_B_ms']<0)
        why['margin_blocks']+=int(z['reason']=='head_margin')
        if orig:
            accepted.append(i)
    check(sorted(accepted)==sorted(r['passed_lengths']),'release drift')

def load(root):
    runs={}
    why=Counter()
    hit=defaultdict(Counter)
    bcache=Counter()
    first=Counter()
    versions=set()
    profiles=set()
    for seed,name in DIRS.items():
        path=root/name
        cfg=json.loads((path/'config.json').read_text())
        check(cfg['seed']==seed,'wrong seed')
        versions.add(json.dumps(cfg['sha256'],sort_keys=True))
        profiles.add(json.dumps(cfg['profile'],sort_keys=True))
        m=profile(cfg['profile'])
        plan=[(rep,tuple(c),ls,p) for rep,c,ls,ps in cfg['plan'] for p in ps]
        check(len(plan)==1552,'plan length')
        i=-1
        with (path/'trials.jsonl').open() as f:
            for i,line in enumerate(f):
                check(i<len(plan),('unexpected extra trial',name,i))
                r=json.loads(line)
                rep,cell,ls,p=plan[i]
                check((r['rep'],tuple(r['cell']),r['lengths'],r['arm'])==plan[i] and not r.get('error'),('plan/trial divergence',name,i))
                if rep==0:
                    continue
                k=(seed,rep,cell,p)
                check(k not in runs and len(r['traces'])==cell[1]+1 and r['deadline_ms']==cell[0],k)
                check(r['delta']['n']==len(r['traces']),('metric n',k))
                ok=[score(t,cell[0]) for t in r['traces']]
                check((ok[0],sum(ok))==(r['a_ok'],r['total_ok']),('scoring',k))
                ts=r['traces']
                for j,t in enumerate(ts[1:]):
                    bcache[p,'unknown']+=int(r['stats']['B_cached'][j] is None)
                    bcache[p,'positive']+=int((r['stats']['B_cached'][j] or 0)>0)
                hit[p][(r['delta']['hits'],r['delta']['cached'])]+=1
                if p==F:
                    decisions(r,(*m,cfg['profile']['model']['post']),why)
                    first['A_miss']+=1-ok[0]
                    first['over_two']+=int(len(r['passed_seq'])>2)
                    last_arrival=max(t['proxy_enqueue_ms'] for t in ts[1:])
                    first_ready=min(t['prepare_self_done_ms'] for t in ts[1:])
                    first['all_in_strict']+=int(last_arrival<first_ready)
                    first['tie_ms']+=int(last_arrival==first_ready)
                    first['late_arrivals']+=int(last_arrival>first_ready)
                    if r.get('choices'):
                        first['late_at_first_decision']+=int(last_arrival>r['choices'][0]['at'])
                    first['pre_ACK_release']+=int(any(t['ready_enqueue_ms']<ts[0]['kv_ack_end_ms'] for t in ts[1:]))
                    first['full_trigger']+=int(r.get('trigger')=='full')

                    first['ACK_pending_at_last_B_arrival']+=int(ts[0]['kv_ack_end_ms']>max(t['proxy_enqueue_ms'] for t in ts[1:]))
                runs[k]=(ok[0],sum(ok),tuple(ls),tuple(r['passed_seq']),tuple(zip(ls,ok[1:])))
        check(i+1==1552,('partial',name))
        with (path/'pairs.csv').open() as f:
            ks=set()
            for v in csv.DictReader(f):
                c=(int(v['slo']),int(v['count']),v['kind'])
                k=(seed,int(v['rep']),c)
                p=v['baseline']
                check((k,p) not in ks and p in ARMS[:-1],'pair key')
                ks.add((k,p))
                x,y=runs[k+(F,)],runs[k+(p,)]
                da=x[0]-y[0];dt=x[1]-y[1]
                check(x[2]==y[2] and (da,dt-da,dt)==tuple(int(v[j]) for j in ('delta_A','delta_B','delta_all')),('pair mismatch',k,p))
            check(len(ks)==1344,'pairs count')
    check(len(runs)==4608 and len(versions)==len(profiles)==1,'mixed versions/profiles or incomplete runs')
    print('CHECK 4608 measured groups, 4032 pair records; scoring and profiles consistent')
    print('DECISIONS',dict(why))
    print('HEAD',dict(first))
    print('PROFILE',m)
    print('CACHE group counters (external,cached), most frequent; per-B unknown/positive')
    for p in ARMS:
        print(p,hit[p].most_common(3),'other',576-sum(n for _,n in hit[p].most_common(3)),bcache[p,'unknown'],bcache[p,'positive'])
    model_check(m)
    return runs

def compare(runs):
    keys=[(s,r,c) for s in DIRS for r in range(1,25) for c in CELLS]
    def aggregate(kk,p):
        records=[runs[k+(p,)] for k in kk]
        return (sum(x[0] for x in records),sum(x[1] for x in records))
    for seed in DIRS:
        sub=[k for k in keys if k[0]==seed]
        check(aggregate(sub,F)+aggregate(sub,S)==EXPECTED[seed],('not the reported totals',seed))
    def d(k,p=S):
        return runs[k+(F,)][1]-runs[k+(p,)][1]
    def pct(kk):
        return 100*sum(d(k) for k in kk)/sum(1+k[2][1] for k in kk)
    print('CELL slo/count/kind | final A/all | SJF2 A/all | delta A/B/all | W/T/L | final passes | omit-cell gain pp')
    macro=[]
    for c in CELLS:
        sub=[k for k in keys if k[2]==c]
        a,t=aggregate(sub,F); b,u=aggregate(sub,S)
        diff=[d(k) for k in sub]
        macro.append(pct(sub))
        print(*c,'|',a,t,'|',b,u,'|',a-b,t-u-a+b,t-u,'|',sum(x>0 for x in diff),diff.count(0),sum(x<0 for x in diff),
              '|',dict(Counter(len(runs[k+(F,)][3]) for k in sub)),'|',round(pct([k for k in keys if k[2]!=c]),3))
    print('GAIN pp pooled',round(pct(keys),3),'equal cells',round(mean(macro),3),
          'omit long and B8',round(pct([k for k in keys if k[2][2]!='long' and k[2][1]!=8]),3),
          'mixed B4 only',round(mean(macro[:4]),3))
    for label,subset in [('over_two', [k for k in keys if len(runs[k+(F,)][3])>2]),
                         ('at_most_two', [k for k in keys if len(runs[k+(F,)][3])<=2])]:
        print('SUBSET',label,'groups',len(subset),'net_vs_SJF2',sum(d(k) for k in subset))
    for p in [F,S,'ordered','text_bypass']:
        by=defaultdict(list)
        for k in keys:
            for length,ok in runs[k+(p,)][4]:
                by[length].append(ok)
        print('TEXT',p,' '.join(f'{l}={sum(by[l])}/{len(by[l])}' for l in NS))
    # Resample full 8-cell rep blocks within seed, preserving same-order contrasts.
    # Conditional descriptive interval for these traces, NOT external generalization.
    for p in (S,'wait_kvbackfill','no_wait_margin'):
        rng=random.Random(20261225)
        blocks=[[sum(d((s,r,c),p) for c in CELLS) for r in range(1,25)] for s in DIRS]
        sims=sorted(100*sum(sum(rng.choices(b,k=len(b))) for b in blocks)/3024 for _ in range(10000))
        print('PAIR',p,'net by seed',[sum(b) for b in blocks],'conditional bootstrap 95% pp',round(sims[249],3),round(sims[9749],3))

if __name__=='__main__':
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--root',type=Path,default=Path('experiment_artifacts'))
    ap.add_argument('--model-only',action='store_true',help='Run only the synthetic decision check with the supplied estimates.')
    args=ap.parse_args()
    if args.model_only:
        model_check((205,{n:dict(gate=g,content=t) for n,g,t in zip(NS,[82,105,142,209],[82,106,142,209])},
                     dict(zip(NS,[123.67,122.5,158,220]))))
    else:
        compare(load(args.root))
