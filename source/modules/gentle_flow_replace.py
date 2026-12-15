"""Build two non-overlapping Gentle Flow volumes; no database writes."""
import json, re, itertools
import numpy as np
import playlist_generator as pg
import transition_optimizer as tr
from comfort_flow_plan import korean

TARGET=7200
REJECTED={"DEEP IN CIVILIZATION", "WHEEL ON — Off Road", "The Blue Kept Calling", "Korean Pork & Lettuce Wraps"}
CONFIRMED_INSTRUMENTAL={"Almost Known - My Own Time"}

def duration(tracks):
    return sum(t['duration_seconds'] for t in tracks)-3*max(0,len(tracks)-1)

def main():
    source=json.loads((pg.ROOT/'playlists/gentle_flow_matched.json').read_text())
    ids={x['song_id'] for x in source['tracks'] if x['match_status']=='matched'}
    base=pg.ROOT/'playlists'
    def old(path): return {t['song_id'] for t in json.loads((base/path).read_text())['tracks']}
    preferred=old('optimized/gentle_flow_volume_1_3fda7d8e.json') | old('locked/65051237b77747d8bf26e0932dfa0f90.json')
    low=old('optimized/gentle_flow_volume_2_4e0afe9e.json')-preferred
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
            if t['title'] in REJECTED:
                excluded.append(t['title']); continue
            if korean(t['title']) or korean(lyrics) or 'korean' in lang:
                if ref: excluded.append(t['title'])
                continue
            if not (t['title'] in CONFIRMED_INSTRUMENTAL or re.fullmatch(r'english|eng|en|영어',lang.strip()) or (ref and re.search(r'[A-Za-z]{2,}',lyrics))):
                if ref: excluded.append(t['title'])
                continue
            if sid in seen: raise ValueError('Duplicate source rows: '+t['title'])
            seen.add(sid); t.update(is_reference=ref,feedback_status='unreviewed')
            try: f=tr.load_features(c,[t])[0]
            except ValueError as e:
                if ref: raise
                skipped.append(str(e)); continue
            (refs if ref else candidates).append((t,f))
    pool=refs+candidates
    anchors=[(t,f) for t,f in pool if t['song_id'] in preferred]
    if len(anchors)<10: raise ValueError('Insufficient preferred tracks')
    refs=anchors
    def similarity_cost(f,r):
        return tr.weighted_cost({ 'core_clap':tr.cosine_cost(f['core_embedding'],r['core_embedding']), 'tempo':tr.tempo_cost(f['effective_tempo'],r['effective_tempo']), 'loudness':tr.bounded_difference(f['integrated_lufs'],r['integrated_lufs'],4), 'percussion':tr.bounded_difference(f['percussive_energy_ratio'],r['percussive_energy_ratio'],.2)})
    # Compare candidates against their five nearest curated references.
    def rank(f): return float(np.mean(sorted(similarity_cost(f,r) for _,r in refs)[:5]))
    ranked=sorted([(rank(f),t,f) for t,f in pool if t['song_id'] not in preferred],key=lambda x:(x[1]['song_id'] in low,not x[1]['is_reference'],x[0],x[1]['title']))
    threshold=float(np.quantile([np.mean(sorted(similarity_cost(f,r) for j,(_,r) in enumerate(refs) if j!=i)[:5]) for i,(_,f) in enumerate(refs)],.9))
    out=base/'gentle_flow_plan_2h.json'
    result=json.loads(out.read_text())
    first,second=result['volumes']
    banned={'CRACK IT','YELLOWJACKET X','WHEEL ON — Quiet Power'}
    removed=[t for t in first['tracks'] if t['title'] in banned]
    if {t['title'] for t in removed}!=banned: raise ValueError('Expected three rejected tracks in Volume 1')
    lookup={t['song_id']:(t,f) for t,f in pool}
    keep=[lookup[t['song_id']] for t in first['tracks'] if t['title'] not in banned]
    used={t['song_id'] for v in result['volumes'] for t in v['tracks']}
    percussion=[f['percussive_energy_ratio'] for _,f in anchors if f['percussive_energy_ratio'] is not None]
    cap=float(np.quantile(percussion,.75))
    limit=float(result['expanded_threshold'])
    eligible=[(cost,t,f) for cost,t,f in ranked if t['song_id'] not in used and t['song_id'] not in low and t['title'] not in banned and cost<=limit and f['percussive_energy_ratio'] is not None and f['percussive_energy_ratio']<=cap]
    current=duration([t for t,f in keep]); best=None
    for n in range(2,5):
        for combo in itertools.combinations(eligible[:45],n):
            sec=current+sum(t['duration_seconds']-3 for _,t,f in combo)
            if abs(sec-TARGET)>300: continue
            score=abs(sec-TARGET)/60+25*sum(c for c,t,f in combo)+2*sum(not t['is_reference'] for c,t,f in combo)
            if best is None or score<best[0]: best=(score,combo)
    if best is None: raise ValueError('No suitable replacements within five minutes; plan unchanged')
    for cost,t,f in best[1]:
        t['gentle_similarity_cost']=cost; keep.append((t,f)); print('Replacement:',t['title'],'cost:',round(cost,4),'percussion:',round(f['percussive_energy_ratio'],4))
    m,_=tr.build_cost_matrix([f for t,f in keep]); order,cost=tr.optimize_order(m); ts=[keep[i][0] for i in order]
    alltracks=ts+second['tracks']; assert len({t['song_id'] for t in alltracks})==len(alltracks)
    assert sum(t['song_id'] in low for t in alltracks)<=2
    first.update(tracks=ts,estimated_seconds=duration(ts),transition_cost=cost)
    result['rejected_titles']=sorted(set(result.get('rejected_titles',[]))|banned)
    result['replacement_percussion_cap']=cap
    backup=out.with_name('gentle_flow_plan_2h_before_replacement.json')
    if not backup.exists(): backup.write_bytes(out.read_bytes())
    tmp=out.with_suffix('.tmp'); tmp.write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False)); tmp.replace(out)
    print('Volume 2 unchanged'); print(f"Volume 1: {len(ts)} tracks | {duration(ts)/60:.2f} min")
    for i,t in enumerate(ts,1): print(f"{i:02d}. {t['title']}")
    print('Plan:',out)
if __name__=='__main__': main()
