"""Resume-safe production of the two approved Gentle Flow adaptive reports."""
import argparse
import fcntl
import hashlib
from pathlib import Path
import production_manager as pm

REPORTS={1: 'gentle_flow_phase17_volume_1_adaptive.json', 2: 'gentle_flow_phase17_volume_2_adaptive.json'}
EXPECTED={1: '1e30dfe4bca2b78273df67e791fa07f2642af54c35f1d231d83a9c7dfb027a11', 2: '70cd01895ab82726c685962fd841cb3c61647c5570165867e5744f18ca28d737'}
MANIFESTS={1: '521ca0529d0ea0b0d428bac424175ccebc7261eca060e80ddb8df21101c05f8e', 2: '6e2e6a5c02fdd87220bbea3936f4a52bb39b14c94eafbd8a5028e8d2db668387'}

def main():
    p=argparse.ArgumentParser(); p.add_argument('--volume',type=int,choices=[1,2]); p.add_argument('--dry-run',action='store_true'); a=p.parse_args()
    reports={n:pm.ROOT/'playlists/adaptive'/name for n,name in REPORTS.items()}
    manifests={}; ids=[]
    for n,path in reports.items():
        if pm.digest(path)!=EXPECTED[n]: raise ValueError('Approved report changed: '+str(path))
        r=pm.read(path); m=Path(r['source_manifest']); manifest=pm.read(m)
        if pm.digest(m)!=MANIFESTS[n] or r['source_manifest_sha256']!=MANIFESTS[n] or manifest['title']!=f'Gentle Flow — Volume {n}': raise ValueError('Manifest mismatch')
        track_ids = [t['song_id'] for t in manifest['tracks']]
        if r['title'] != manifest['title'] or track_ids != [t['song_id'] for t in r['tracks']] or not all(t['is_reference'] for t in manifest['tracks']):
            raise ValueError('Approved order/membership mismatch')
        if r['crossfade_candidates'] != [1.0, 2.0, 3.0, 4.0] or len(r['transitions']) != len(track_ids)-1 or r['total_crossfade_seconds'] != sum(t['selected']['crossfade_seconds'] for t in r['transitions']):
            raise ValueError('Crossfade policy mismatch')
        for i,t in enumerate(r['transitions']):
            if (t['from_song_id'],t['to_song_id']) != (track_ids[i],track_ids[i+1]) or t['selected']['crossfade_seconds'] not in (1.0, 2.0, 3.0, 4.0) or t['selected']['crossfade_frames'] != t['selected']['crossfade_seconds'] * r['sample_rate']:
                raise ValueError('Invalid transition')
        manifests[n]=manifest; ids.extend(track_ids)
        print(f'APPROVED REPORT VERIFIED: Volume {n}, {len(track_ids)} tracks, 1–4 second adaptive crossfades', flush=True)
    if len(ids)!=len(set(ids)) or len(ids)!=57 or [len(manifests[n]['tracks']) for n in (1,2)]!=[29,28]: raise ValueError('Approved membership mismatch')
    pm.JOBS.mkdir(exist_ok=True)
    with (pm.JOBS/'.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        for n,path in reports.items():
            if a.volume and n!=a.volume: continue
            jid=hashlib.sha256(('gentle-phase17-production-v2:'+EXPECTED[n]).encode()).hexdigest()[:32]
            job=pm.JOBS/jid
            if a.dry_run:
                job.mkdir(exist_ok=True)
                pm.run(job,'preflight','audio_mixer_v2.py',[path,'--method','adaptive','--dry-run'])
                continue
            job.mkdir(exist_ok=True)
            c=dict(command='gentle-flow-phase17',title=manifests[n]['title'],method='adaptive',encoder='h264_videotoolbox',dissolve=2,category='Relaxing Music',cleanup_duplicates=False)
            if not (job/'state.json').exists():
                pm.save(job/'configuration.json',c)
                pm.save(job/'state.json',dict(job_id=jid,created_at=pm.now(),stages={'adaptive':'COMPLETED',**dict.fromkeys(['audio','video','publication','register'],'PENDING')},outputs={'adaptive':{'path':str(path),'sha256':EXPECTED[n]}}))
            elif pm.read(job/'configuration.json')!=c: raise ValueError('Job configuration changed')
            print('JOB ID:',jid,flush=True)
            pm.execute(job)
            print('Delivery:',pm.read(job/'state.json')['outputs']['register']['path'],flush=True)

if __name__=='__main__': main()
