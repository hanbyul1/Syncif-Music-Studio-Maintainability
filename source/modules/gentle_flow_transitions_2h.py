"""Build Gentle Flow manifests and analyze adaptive boundaries without changing Gentle Flow."""
import argparse
import hashlib
import json
import sys
from pathlib import Path
from datetime import datetime, timezone
import analyze_transitions as analysis
import transition_optimizer as tr

ROOT = Path(__file__).resolve().parent.parent

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--volume', type=int, choices=[1,2])
    args = parser.parse_args()
    plan_path = ROOT / 'playlists/gentle_flow_plan_2h.json'
    raw = plan_path.read_bytes()
    plan = json.loads(raw)
    volumes = plan['volumes']
    ids = [t['song_id'] for v in volumes for t in v['tracks']]
    if plan['playlist'] != 'Gentle Flow' or len(volumes)!=2 or len(ids)!=len(set(ids)) or [len(v['tracks']) for v in volumes]!=[27,30]:
        raise ValueError('Unexpected Gentle Flow plan membership')
    import re
    rejected=set(plan.get('rejected_titles',[])) | {'CRACK IT','YELLOWJACKET X','WHEEL ON — Quiet Power','DEEP IN CIVILIZATION','WHEEL ON — Off Road'}
    for v in volumes:
        for t in v['tracks']:
            if t['title'] in rejected or re.search(r'[가-힣ㄱ-ㅎㅏ-ㅣ]',t['title']):
                raise ValueError('Excluded track: '+t['title'])
        if abs(sum(t['duration_seconds'] for t in v['tracks'])-3*(len(v['tracks'])-1)-7200)>300:
            raise ValueError('Duration outside approved range')
    ref = json.loads((ROOT/'playlists/gentle_flow_matched.json').read_text())['summary']
    directory = ROOT/'playlists/optimized'
    directory.mkdir(parents=True, exist_ok=True)
    (ROOT/'cache').mkdir(exist_ok=True)
    for number, volume in enumerate(volumes,1):
        if args.volume and number != args.volume:
            continue
        tracks = volume['tracks']
        for track in tracks:
            tr.verify_source(track,'audio')
            tr.verify_source(track,'image')
        fingerprint = hashlib.sha256(raw + str(number).encode()).hexdigest()
        duration = sum(t['duration_seconds'] for t in tracks)-3*(len(tracks)-1)
        manifest = dict(title=volume['title'], artist='SYNCIF', generation_id=fingerprint[:32], optimization_id=fingerprint[32:], created_at=datetime.now(timezone.utc).isoformat(), generator_version='gentle-15.2', reference_playlist_id=ref['playlist_id'], reference_playlist_name='Gentle Flow', selection_mode='mixed', recommendation_mode='sound', target_duration_seconds=7200, estimated_duration_seconds=duration, duration_difference_seconds=duration-7200, crossfade_seconds=3.0, track_count=len(tracks), reference_count=sum(t['is_reference'] for t in tracks), new_track_count=sum(not t['is_reference'] for t in tracks), actual_reference_ratio=sum(t['is_reference'] for t in tracks)/len(tracks), ordering_status='optimized', tracks=tracks, configuration={'sample_rate':44100,'audio_channels':2,'video_width':1920,'video_height':1080,'video_fps':30}, data_fingerprint=fingerprint, model_revision=plan['model_revision'])
        manifest['tracks']=tr.rebuild_timeline(manifest,list(range(len(tracks))))
        path=directory/f'gentle_flow_2h_volume_{number}_{fingerprint[:8]}.json'
        path.write_text(json.dumps(manifest,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
        # Keep the existing acoustically optimized order; evaluate actual audio boundaries.
        old_candidates=analysis.adaptive.CROSSFADE_CANDIDATES
        old_argv=sys.argv[:]
        try:
            analysis.adaptive.CROSSFADE_CANDIDATES=(1,2,3,4)
            sys.argv=[str(Path(analysis.__file__)),str(path)]
            analysis.main()
        finally:
            analysis.adaptive.CROSSFADE_CANDIDATES=old_candidates
            sys.argv=old_argv
        print('Gentle Flow manifest:',path)
    print('Phase 15.2 complete for requested volumes. No audio/video rendered.')

if __name__=='__main__':
    main()
