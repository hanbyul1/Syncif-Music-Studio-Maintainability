import argparse, fcntl, hashlib
import production_manager as pm

def main():
    p=argparse.ArgumentParser(); p.add_argument('--dry-run',action='store_true'); a=p.parse_args()
    path=pm.ROOT/'playlists/adaptive/life_stories_phase20_volume_1_adaptive.json'
    mpath=pm.ROOT/'playlists/optimized/life_stories_phase20_volume_1.json'
    r=pm.read(path); m=pm.read(mpath); preview=pm.ROOT/'playlists/life_stories_phase20_preview.json'
    if pm.digest(preview)!='6591a288fcb4886ff8c7db309371b70ade7ae6ba7f99e40a9c31587dda7036af': raise ValueError('Preview changed')
    ids=[t['song_id'] for t in pm.read(preview)['tracks']]
    if len(ids)!=19 or len(set(ids))!=19 or any([t['song_id'] for t in x['tracks']]!=ids for x in (m,r)): raise ValueError('Membership/order mismatch')
    if r['source_manifest_sha256']!=pm.digest(mpath) or r['title']!=m['title'] or m['title']!='우리말 노래 — 삶과 이야기 — Volume 1': raise ValueError('Manifest mismatch')
    if r['crossfade_candidates']!=[1.,2.,3.,4.] or len(r['transitions'])!=18: raise ValueError('Transition policy mismatch')
    for i,t in enumerate(r['transitions']):
        if (t['from_song_id'],t['to_song_id'])!=(ids[i],ids[i+1]) or t['selected']['crossfade_seconds'] not in (1.,2.,3.,4.) or t['selected']['crossfade_frames']!=t['selected']['crossfade_seconds']*r['sample_rate']: raise ValueError('Invalid transition')
    if abs(r['total_crossfade_seconds']-40)>0.001 or abs(r['estimated_duration_seconds']-4337.52)>0.02: raise ValueError('Approved analysis changed')
    if pm.digest(mpath)!='648ccacb556837c8495f05316986e8601fd80c2b5867f6b50d6d963b0f091e1a' or pm.digest(path)!='11cfb256f595b4ec0c5cb8e91cef44bd8e429b64697d63a3790ff3be691ff147': raise ValueError('Approved manifest or analysis changed')
    digest=pm.digest(path); jid=hashlib.sha256(('life-stories-phase20:'+digest).encode()).hexdigest()[:32]
    pm.JOBS.mkdir(exist_ok=True)
    with (pm.JOBS/'.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        job=pm.JOBS/jid; job.mkdir(exist_ok=True)
        print('VERIFIED: 19 tracks, 18 transitions, chronological order',flush=True)
        if a.dry_run:
            pm.run(job,'preflight','audio_mixer_v2.py',[path,'--method','adaptive','--dry-run']); return
        c=dict(command='life-stories-phase20',title=m['title'],method='adaptive',encoder='h264_videotoolbox',dissolve=2,category='Korean Music',cleanup_duplicates=False)
        if not (job/'state.json').exists():
            pm.save(job/'configuration.json',c)
            pm.save(job/'state.json',dict(job_id=jid,created_at=pm.now(),stages={'adaptive':'COMPLETED',**dict.fromkeys(['audio','video','publication','register'],'PENDING')},outputs={'adaptive':{'path':str(path),'sha256':digest}}))
        elif pm.read(job/'configuration.json')!=c: raise ValueError('Job configuration changed')
        print('JOB ID:',jid,flush=True); pm.execute(job)
        print('Delivery:',pm.read(job/'state.json')['outputs']['register']['path'],flush=True)
if __name__=='__main__': main()
