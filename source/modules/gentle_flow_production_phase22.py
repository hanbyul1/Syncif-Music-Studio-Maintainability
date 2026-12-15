import argparse, fcntl, hashlib
import production_manager as pm

def main():
    p=argparse.ArgumentParser(); p.add_argument('--dry-run',action='store_true'); p.add_argument('--sha256'); a=p.parse_args()
    path=pm.ROOT/'playlists/adaptive/gentle_flow_phase22_volume_1_adaptive.json'
    mpath=pm.ROOT/'playlists/optimized/gentle_flow_phase22_volume_1.json'
    r=pm.read(path); m=pm.read(mpath); preview=pm.ROOT/'playlists/gentle_flow_phase22_preview.json'
    ids=[t['song_id'] for t in pm.read(preview)['tracks']]
    if len(ids)!=30 or len(set(ids))!=30 or any([t['song_id'] for t in x['tracks']]!=ids for x in (m,r)): raise ValueError('Membership/order mismatch')
    if any(v['title']==m['title'] for v in pm.registry().values()): raise ValueError('Volume already registered')
    if r['source_manifest_sha256']!=pm.digest(mpath) or r['title']!=m['title'] or m['title']!='Gentle Flow — Volume 1': raise ValueError('Manifest mismatch')
    if r['crossfade_candidates']!=[1.,2.,3.,4.] or len(r['transitions'])!=29: raise ValueError('Transition policy mismatch')
    for i,t in enumerate(r['transitions']):
        if (t['from_song_id'],t['to_song_id'])!=(ids[i],ids[i+1]) or t['selected']['crossfade_seconds'] not in (1.,2.,3.,4.) or t['selected']['crossfade_frames']!=t['selected']['crossfade_seconds']*r['sample_rate']: raise ValueError('Invalid transition')
    if [t["local_title"] for t in pm.read(preview)["tracks"]] != ['The Tree of Life', 'EVENT HORIZON — ALL AT ONCE', 'What Stays', 'Still Carried', 'KEPT HERE', 'JUST THERE', 'A LITTLE ROOM', 'The Older Shore', 'Room for the Edges', 'A Quiet Mile', 'A Little Further', 'LINGERING LIGHT', 'The Road Remains', 'CRYSTAL WITHIN', 'Smooth and Low', 'NOT EMPTY', 'CROSSED', 'SUPERPOSITION', 'The Weight We Carry', 'What Still Remains', 'Little by Little, We Grow', 'My Soul Knew You', 'What It Took to Get Here', 'Scrolling Back to You', 'In the Light of Your Picture', 'You’ve Made It This Far', 'What Carried Me', 'What I Meant to Say', 'Up Again', 'Just Begin']: raise ValueError("Unexpected approved track titles/order")
    digest=pm.digest(path); jid=hashlib.sha256(('gentle-flow-phase22:'+digest).encode()).hexdigest()[:32]
    if not a.dry_run and a.sha256 != digest: raise ValueError("Pass approved analysis SHA-256")
    print("Analysis SHA-256:",digest,flush=True)
    pm.JOBS.mkdir(exist_ok=True)
    with (pm.JOBS/'.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        job=pm.JOBS/jid; job.mkdir(exist_ok=True)
        print('VERIFIED: 30 tracks, 29 transitions, playlist order',flush=True)
        if a.dry_run:
            pm.run(job,'preflight','audio_mixer_v2.py',[path,'--method','adaptive','--dry-run']); return
        c=dict(command='gentle-flow-phase22',title=m['title'],method='adaptive',encoder='h264_videotoolbox',dissolve=2,category='Relaxing Music',cleanup_duplicates=False)
        if not (job/'state.json').exists():
            pm.save(job/'configuration.json',c)
            pm.save(job/'state.json',dict(job_id=jid,created_at=pm.now(),stages={'adaptive':'COMPLETED',**dict.fromkeys(['audio','video','publication','register'],'PENDING')},outputs={'adaptive':{'path':str(path),'sha256':digest}}))
        elif pm.read(job/'configuration.json')!=c: raise ValueError('Job configuration changed')
        print('JOB ID:',jid,flush=True); pm.execute(job)
        print('Delivery:',pm.read(job/'state.json')['outputs']['register']['path'],flush=True)
if __name__=='__main__': main()
