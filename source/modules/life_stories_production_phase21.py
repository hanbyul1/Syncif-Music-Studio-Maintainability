import argparse, fcntl, hashlib
import production_manager as pm

def main():
    p=argparse.ArgumentParser(); p.add_argument('--dry-run',action='store_true'); p.add_argument('--sha256'); a=p.parse_args()
    path=pm.ROOT/'playlists/adaptive/life_stories_phase21_volume_1_adaptive.json'
    mpath=pm.ROOT/'playlists/optimized/life_stories_phase21_volume_1.json'
    r=pm.read(path); m=pm.read(mpath); preview=pm.ROOT/'playlists/life_stories_phase21_preview.json'
    ids=[t['song_id'] for t in pm.read(preview)['tracks']]
    if len(ids)!=18 or len(set(ids))!=18 or any([t['song_id'] for t in x['tracks']]!=ids for x in (m,r)): raise ValueError('Membership/order mismatch')
    if r['source_manifest_sha256']!=pm.digest(mpath) or r['title']!=m['title'] or m['title']!='우리말 노래 — 삶과 이야기 — Volume 1': raise ValueError('Manifest mismatch')
    if r['crossfade_candidates']!=[1.,2.,3.,4.] or len(r['transitions'])!=17: raise ValueError('Transition policy mismatch')
    for i,t in enumerate(r['transitions']):
        if (t['from_song_id'],t['to_song_id'])!=(ids[i],ids[i+1]) or t['selected']['crossfade_seconds'] not in (1.,2.,3.,4.) or t['selected']['crossfade_frames']!=t['selected']['crossfade_seconds']*r['sample_rate']: raise ValueError('Invalid transition')
    if ids != ['4f77b83a309c0ce92e29561521028d20f796d51dfe220ad69191a3cf12784a53', '2ff618d70450d709b3f81e9d0e78c7eec428750d5a93b5d7a6dfdedecff7b64f', '90f8aeb3f05088c231ac6d5e0c1fa54969aba7132407a2ab0939abb9e87cfab9', '4609df05397d246ea1f6866e36de298bdab816848e275486d7bb17c0226e5c90', 'a54efd67885b371759b1ae6ec2c06cc58eadef28e387936f8f7aa4f92e69cea5', '1e558065d1fda5c4891b222962742ec49bf5ce50656826f1adaa25d2964ff419', 'fe840d272373eca71e0a38871eebef257a2c106bdc05cc1c3b5fc874b29f3ca4', '17a894dae53ab7543e8e144f44099b9272fb670d30ff8cd2f59a408303da5410', 'ada98b22257e2fa5b7e9486add7b8c208c897494c526882a8e55792549153525', 'f1e96e6977ecb4b5a9b33863fe193dc625a72f1d14e989eaa9550bee874ccd6a', '0357190809a3b258a517f00444b0a39edadc9d42bc2d1c7ed8973710f3b13903', 'ba347bdc135f48665549c5069d6b00937582ee41c4bc4604c9fed9b74a21b1e7', '468ee713f6b660cb042d2f17597466dc25c0c75873dbe3f3d550a79bca0c243f', '7f6280805df99fd85cad164c547be09f1a15c77601ddc911f9b3d4cd4089c100', 'f5dd8b0da66b69c4324be56cae2a8f5cfc2585fbd9f48aad07e37fd36914e21d', 'b28efdf241a7c154768d26325bddb47e23801d0134325fec002f219c72a8a51e', 'e898e77f8c6dc51510412feba9107508d733e081b608eb0e8307d3a82657f558', 'fd1a6d9b4c71003513a4021a53b5e02b9b94c3c26129e93b518bed8fe8ef32df']: raise ValueError("Unexpected membership/order")
    digest=pm.digest(path); jid=hashlib.sha256(('life-stories-phase21:'+digest).encode()).hexdigest()[:32]
    if not a.dry_run and a.sha256 != digest: raise ValueError("Pass approved analysis SHA-256")
    print("Analysis SHA-256:",digest,flush=True)
    pm.JOBS.mkdir(exist_ok=True)
    with (pm.JOBS/'.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        job=pm.JOBS/jid; job.mkdir(exist_ok=True)
        print('VERIFIED: 18 tracks, 17 transitions, chronological order',flush=True)
        if a.dry_run:
            pm.run(job,'preflight','audio_mixer_v2.py',[path,'--method','adaptive','--dry-run']); return
        c=dict(command='life-stories-phase21',title=m['title'],method='adaptive',encoder='h264_videotoolbox',dissolve=2,category='Korean Music',cleanup_duplicates=False)
        if not (job/'state.json').exists():
            pm.save(job/'configuration.json',c)
            pm.save(job/'state.json',dict(job_id=jid,created_at=pm.now(),stages={'adaptive':'COMPLETED',**dict.fromkeys(['audio','video','publication','register'],'PENDING')},outputs={'adaptive':{'path':str(path),'sha256':digest}}))
        elif pm.read(job/'configuration.json')!=c: raise ValueError('Job configuration changed')
        print('JOB ID:',jid,flush=True); pm.execute(job)
        print('Delivery:',pm.read(job/'state.json')['outputs']['register']['path'],flush=True)
if __name__=='__main__': main()
