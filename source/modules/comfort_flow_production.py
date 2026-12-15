"""Resume-safe production of the two approved Comfort Flow adaptive reports."""
import argparse
import fcntl
import hashlib
from pathlib import Path
import production_manager as pm

REPORTS={1:'comfort_flow_2h_volume_1_82ab2dbc_adaptive.json',2:'comfort_flow_2h_volume_2_ae95292f_adaptive.json'}
EXPECTED={1: 'def90decdc83f7e68d27e981bb7959451014954345b02d735e7db1bbf4735f65', 2: 'ffc8ebc14de16e90bb0d02287316ea0b316e1cb676b89862e6c4d17f67cc18ee'}

def main():
    p=argparse.ArgumentParser(); p.add_argument('--volume',type=int,choices=[1,2]); p.add_argument('--dry-run',action='store_true'); a=p.parse_args()
    reports={n:pm.ROOT/'playlists/adaptive'/name for n,name in REPORTS.items()}
    manifests={}; ids=[]
    for n,path in reports.items():
        if pm.digest(path)!=EXPECTED[n]: raise ValueError('Approved report changed: '+str(path))
        r=pm.read(path); m=Path(r['source_manifest']); manifest=pm.read(m)
        if pm.digest(m)!=r['source_manifest_sha256'] or manifest['title']!=f'Comfort Flow — Volume {n}': raise ValueError('Manifest mismatch')
        manifests[n]=manifest; ids.extend(t['song_id'] for t in manifest['tracks'])
    if len(ids)!=len(set(ids)) or len(ids)!=60 or sum(t['is_reference'] for m in manifests.values() for t in m['tracks'])!=41 or not all(t['is_reference'] for t in manifests[1]['tracks']): raise ValueError('Approved membership mismatch')
    pm.JOBS.mkdir(exist_ok=True)
    with (pm.JOBS/'.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        for n,path in reports.items():
            if a.volume and n!=a.volume: continue
            jid=hashlib.sha256(('comfort-production-v1:'+EXPECTED[n]).encode()).hexdigest()[:32]
            job=pm.JOBS/jid
            if a.dry_run:
                job.mkdir(exist_ok=True)
                pm.run(job,'preflight','audio_mixer_v2.py',[path,'--method','adaptive','--dry-run'])
                continue
            job.mkdir(exist_ok=True)
            c=dict(command='comfort-flow',title=manifests[n]['title'],method='adaptive',encoder='h264_videotoolbox',dissolve=2,category='Comfortable Mid-Tempo Music',cleanup_duplicates=False)
            if not (job/'state.json').exists():
                pm.save(job/'configuration.json',c)
                pm.save(job/'state.json',dict(job_id=jid,created_at=pm.now(),stages={'adaptive':'COMPLETED',**dict.fromkeys(['audio','video','publication','register'],'PENDING')},outputs={'adaptive':{'path':str(path),'sha256':EXPECTED[n]}}))
            elif pm.read(job/'configuration.json')!=c: raise ValueError('Job configuration changed')
            print('JOB ID:',jid,flush=True)
            pm.execute(job)
            print('Delivery:',pm.read(job/'state.json')['outputs']['register']['path'],flush=True)

if __name__=='__main__': main()
