"""Build two non-overlapping Comfort Flow volumes; no database writes."""
import json, re, random, itertools
import numpy as np
import playlist_generator as pg
import transition_optimizer as tr
from comfort_flow_plan import korean

TARGET=7200

def duration(tracks):
    return sum(t['duration_seconds'] for t in tracks)-3*max(0,len(tracks)-1)

def main():
    source=json.loads((pg.ROOT/'playlists/comfort_flow_matched.json').read_text())
    ids={x['song_id'] for x in source['tracks'] if x['match_status']=='matched'}
    if len(ids)!=42: raise ValueError('Expected 42 matched reference tracks')
    refs=[]; candidates=[]; excluded=[]; skipped=[]
    with pg.connect() as c:
        c.execute('PRAGMA query_only=ON')
        revisions=c.execute("SELECT DISTINCT model_revision FROM clap_embeddings WHERE status='complete' AND model_name=?",(tr.MODEL_NAME,)).fetchall()
        if len(revisions)!=1: raise ValueError('Expected one CLAP revision')
        tr.MODEL_REVISION=revisions[0][0]
        rows=c.execute('''SELECT s.id AS song_id,s.title,s.status AS local_status,a.duration_seconds,a.audio_path AS analyzed_path,m.language,m.lyrics_text,af.file_path AS audio_path,af.file_size AS audio_size,af.modified_ns AS audio_modified_ns,im.file_path AS image_path,im.file_size AS image_size,im.modified_ns AS image_modified_ns FROM songs s JOIN audio_features a ON a.song_id=s.id AND a.status='complete' LEFT JOIN song_metadata m ON m.song_id=s.id JOIN song_files af ON af.song_id=s.id AND af.file_type='audio' JOIN song_files im ON im.song_id=s.id AND im.file_type='video_image' WHERE s.status='video_ready' ORDER BY s.id''').fetchall()
        seen=set()
        for row in rows:
            t=dict(row); sid=t['song_id']; ref=sid in ids
            lang=(t.pop('language') or '').casefold(); lyrics=t.pop('lyrics_text') or ''
            if korean(t['title']) or korean(lyrics) or 'korean' in lang:
                if ref: excluded.append(t['title'])
                continue
            if not ref and (not re.fullmatch(r'english|eng|en|영어',lang.strip()) or not lyrics.strip()): continue
            if sid in seen: raise ValueError('Duplicate source rows: '+t['title'])
            seen.add(sid); t.update(is_reference=ref,feedback_status='unreviewed')
            try: f=tr.load_features(c,[t])[0]
            except ValueError as e:
                if ref: raise
                skipped.append(str(e)); continue
            (refs if ref else candidates).append((t,f))
    if len(refs)!=41 or excluded!=['손 많이 가는 남자']: raise ValueError('Unexpected reference membership')
    out=pg.ROOT/'playlists/comfort_flow_plan_2h.json'
    original=json.loads(out.read_text())
    banned={'WHEEL ON — Off Road','DEEP IN CIVILIZATION'}
    lookup={t['song_id']:(t,f) for t,f in refs+candidates}
    first=original['volumes'][0]
    old=original['volumes'][1]['tracks']
    removed=[t for t in old if t['title'] in banned]
    if len(removed)!=2: raise ValueError('Expected both rejected tracks in original Volume 2')
    second=[lookup[t['song_id']] for t in old if t['title'] not in banned]
    used={t['song_id'] for t in first['tracks']+old}
    if any(t['title'] in banned for t in first['tracks']): raise ValueError('Rejected track in Volume 1')
    def similarity_cost(f,r):
        return tr.weighted_cost({ 'core_clap':tr.cosine_cost(f['core_embedding'],r['core_embedding']), 'tempo':tr.tempo_cost(f['effective_tempo'],r['effective_tempo']), 'loudness':tr.bounded_difference(f['integrated_lufs'],r['integrated_lufs'],4), 'percussion':tr.bounded_difference(f['percussive_energy_ratio'],r['percussive_energy_ratio'],.2)})
    # Compare candidates against their five nearest curated references.
    def rank(f): return float(np.mean(sorted(similarity_cost(f,r) for _,r in refs)[:5]))
    ranked=sorted([(rank(f),t,f) for t,f in candidates],key=lambda x:(x[0],x[1]['title']))
    # Reject candidates farther away than the 90th percentile of curated leave-one-out distances.
    threshold=float(np.quantile([np.mean(sorted(similarity_cost(f,r) for j,(_,r) in enumerate(refs) if j!=i)[:5]) for i,(_,f) in enumerate(refs)],.9))
    pool=[(cost,t,f) for cost,t,f in ranked if cost<=threshold and t['song_id'] not in used and t['title'] not in banned]
    if len(pool)<2: raise ValueError('Not enough eligible replacement candidates')
    def pair_score(pair):
        return abs(duration([t for t,f in second]+[x[1] for x in pair])-TARGET)/60 + 30*sum(x[0] for x in pair)
    pair=min(itertools.combinations(pool,2),key=pair_score)
    for cost,t,f in pair:
        t['comfort_similarity_cost']=cost; second.append((t,f)); print('Replacement:',t['title'],'| cost:',round(cost,4))
    m,_=tr.build_cost_matrix([f for t,f in second]); order,cost=tr.optimize_order(m)
    ts=[second[i][0] for i in order]; sec=duration(ts)
    if len(ts)!=30 or len({t['song_id'] for t in first['tracks']+ts})!=60: raise ValueError('Unexpected track count or overlap')
    if abs(sec-TARGET)>300: raise ValueError('Replacement duration outside five-minute tolerance')
    result=dict(original); result['rejected_by_user']=sorted(banned)
    result['volumes']=[first,dict(title=original['volumes'][1]['title'],estimated_seconds=sec,transition_cost=cost,tracks=ts)]
    backup=out.with_name('comfort_flow_plan_2h_before_feedback.json')
    if not backup.exists(): backup.write_bytes(out.read_bytes())
    tmp=out.with_suffix('.tmp'); tmp.write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False)); tmp.replace(out)
    print('Volume 1 unchanged')
    print(f'Volume 2: {len(ts)} tracks | {sec/60:.2f} min')
    for i,t in enumerate(ts,1): print(f'{i:02d}. [{"reference" if t["is_reference"] else "new"}] {t["title"]}')
    print('Plan:',out,'Backup:',backup)
if __name__=='__main__': main()
