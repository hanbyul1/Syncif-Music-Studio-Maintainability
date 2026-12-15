"""Produce the approved Rhythmic Flow volume without recomputing transitions."""
import argparse
import fcntl
import hashlib
from pathlib import Path
import production_manager as pm

REPORT = 'rhythmic_flow_2h_volume_1_23684b4e_adaptive.json'
EXPECTED = '6058a9e2e523dfbee379f35a22ef26236152b71085883dedda9bbaea391dac46'
MANIFEST = '40d290ca1f359d6d6accb06c6117a5d39acb815651dbfe2aa2c3b0a65b1ffc62'
TITLE = 'Rhythmic Flow — Volume 1'

def main():
    p = argparse.ArgumentParser()
    p.add_argument('--dry-run', action='store_true')
    a = p.parse_args()
    path = pm.ROOT / 'playlists/adaptive' / REPORT
    if pm.digest(path) != EXPECTED:
        raise ValueError('Approved adaptive report changed')
    r = pm.read(path)
    m = Path(r['source_manifest'])
    if pm.digest(m) != MANIFEST or r['source_manifest_sha256'] != MANIFEST:
        raise ValueError('Approved manifest changed')
    manifest = pm.read(m)
    ids = [t['song_id'] for t in manifest['tracks']]
    if manifest['title'] != TITLE or r['title'] != TITLE or len(ids) != 37 or len(set(ids)) != 37 or not all(t['is_reference'] for t in manifest['tracks']) or ids != [t['song_id'] for t in r['tracks']]:
        raise ValueError('Approved membership/order mismatch')
    if len(r['transitions']) != 36 or r['crossfade_candidates'] != [1.0, 2.0, 3.0, 4.0] or r['total_crossfade_seconds'] != 84 or sum(t['selected']['crossfade_seconds'] for t in r['transitions']) != 84:
        raise ValueError('Crossfade policy mismatch')
    for i,t in enumerate(r['transitions']):
        if (t['from_song_id'],t['to_song_id']) != (ids[i],ids[i+1]) or t['selected']['crossfade_seconds'] not in (1.0, 2.0, 3.0, 4.0) or t['selected']['crossfade_frames'] != t['selected']['crossfade_seconds'] * r['sample_rate']:
            raise ValueError('Invalid transition')
    print('APPROVED REPORT VERIFIED: 37 tracks, 36 transitions, 1–4 second adaptive crossfades', flush=True)
    pm.JOBS.mkdir(exist_ok=True)
    with (pm.JOBS/'.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        jid = hashlib.sha256(('rhythmic-production-v2:'+EXPECTED).encode()).hexdigest()[:32]
        job = pm.JOBS/jid
        job.mkdir(exist_ok=True)
        if a.dry_run:
            pm.run(job,'preflight','audio_mixer_v2.py',[path,'--method','adaptive','--dry-run'])
            return
        c = dict(command='rhythmic-flow',title=TITLE,method='adaptive',encoder='h264_videotoolbox',dissolve=2,category='Rhythmic Music',cleanup_duplicates=False)
        if not (job/'state.json').exists():
            pm.save(job/'configuration.json',c)
            pm.save(job/'state.json',dict(job_id=jid,created_at=pm.now(),stages={'adaptive':'COMPLETED',**dict.fromkeys(['audio','video','publication','register'],'PENDING')},outputs={'adaptive':{'path':str(path),'sha256':EXPECTED}}))
        elif pm.read(job/'configuration.json') != c:
            raise ValueError('Job configuration changed')
        print('JOB ID:',jid,flush=True)
        pm.execute(job)
        print('Delivery:',pm.read(job/'state.json')['outputs']['register']['path'],flush=True)

if __name__ == '__main__':
    main()
