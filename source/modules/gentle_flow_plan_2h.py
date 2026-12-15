"""Build two non-overlapping Gentle Flow volumes; no database writes."""
import json, re, random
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
    first=[]; second=[]
    for t,f in sorted(anchors,key=lambda x:-x[0]['duration_seconds']):
        min([first,second],key=lambda g:duration([x for x,_ in g])).append((t,f))
    low_count=0
    for cost,t,f in ranked:
        if cost>threshold: continue
        if t['song_id'] in low and low_count>=2: continue
        g=min([first,second],key=lambda g:duration([x for x,_ in g]))
        if abs(duration([x for x,_ in g]+[t])-TARGET)<abs(duration([x for x,_ in g])-TARGET):
            t['gentle_similarity_cost']=cost; g.append((t,f)); low_count+=int(t['song_id'] in low)
    # Expand only as needed, in similarity order, up to the anchor 99th percentile
    # plus a small absolute tolerance. Preserve the old-volume-2 cap.
    expanded_threshold=float(np.quantile([np.mean(sorted(similarity_cost(f,r) for j,(_,r) in enumerate(refs) if j!=i)[:5]) for i,(_,f) in enumerate(refs)],.99))+0.025
    used={t['song_id'] for t,f in first+second}
    for cost,t,f in sorted(ranked,key=lambda x:(x[1]['song_id'] in low,x[0],not x[1]['is_reference'],x[1]['title'])):
        if cost>expanded_threshold or t['song_id'] in used: continue
        if t['song_id'] in low and low_count>=2: continue
        g=min([first,second],key=lambda g:duration([x for x,_ in g]))
        current=duration([x for x,_ in g])
        if current>=TARGET-60: break
        if abs(duration([x for x,_ in g]+[t])-TARGET)<abs(current-TARGET):
            t['gentle_similarity_cost']=cost; g.append((t,f)); used.add(t['song_id']); low_count+=int(t['song_id'] in low)
            print('Expanded candidate:',t['title'],'cost:',round(cost,4))
    assert len({t['song_id'] for t,f in first+second})==len(first)+len(second)
    assert low_count<=2
    print('Expanded threshold:',expanded_threshold)
    print('Preferred tracks:',len(anchors),'Old Volume 2 tracks:',low_count,'Excluded:',excluded)
    result={'playlist':'Gentle Flow','model_revision':tr.MODEL_REVISION,'excluded':excluded,'candidate_threshold':threshold,'expanded_threshold':expanded_threshold,'rejected_titles':sorted(REJECTED),'skipped_candidates':skipped,'volumes':[]}
    for n,group in enumerate([first,second],1):
        m,_=tr.build_cost_matrix([f for t,f in group]); order,cost=tr.optimize_order(m); ts=[group[i][0] for i in order]; sec=duration(ts)
        result['volumes'].append(dict(title=f'Gentle Flow — Volume {n}',estimated_seconds=sec,transition_cost=cost,tracks=ts))
        print(f'\nVolume {n}: {len(ts)} tracks | {sec/60:.2f} min')
        for i,t in enumerate(ts,1): print(f'{i:02d}. [{"old 1/3" if t["song_id"] in preferred else "old 2" if t["song_id"] in low else "reference" if t["is_reference"] else "new"}] {t["title"]}')
        if abs(sec-TARGET)>300: print('WARNING: more than five minutes from target; review before production.')
    out=pg.ROOT/'playlists/gentle_flow_plan_2h.json'; backup=out.with_name('gentle_flow_plan_2h_before_refinement.json');
    if out.exists() and not backup.exists(): backup.write_bytes(out.read_bytes())
    tmp=out.with_suffix('.tmp'); tmp.write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False)); tmp.replace(out); print('Plan:',out)
if __name__=='__main__': main()
