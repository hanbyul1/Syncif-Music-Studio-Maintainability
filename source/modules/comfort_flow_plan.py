"""Read-only planning for the curated Comfort Flow playlist."""
import argparse, json, re, unicodedata, random
from pathlib import Path
import numpy as np
import playlist_generator as pg
import transition_optimizer as tr


def korean(text):
    return bool(re.search(r'[\u1100-\u11ff\u3130-\u318f\uac00-\ud7ff]', unicodedata.normalize('NFC', text or '')))


def main():
    p=argparse.ArgumentParser(); p.add_argument('--volumes',type=int,choices=[2,3],default=3); a=p.parse_args()
    source=json.loads((pg.ROOT/'playlists/comfort_flow_matched.json').read_text())
    tracks=[]; excluded=[]; review=[]
    with pg.connect() as c:
        c.execute('PRAGMA query_only=ON')
        for item in source['tracks']:
            if item['match_status']!='matched': raise ValueError('Unmatched playlist entry')
            row=c.execute('''SELECT s.title,s.status AS local_status,a.duration_seconds,a.audio_path AS analyzed_path,m.language,m.lyrics_text,af.file_path AS audio_path,af.file_size AS audio_size,af.modified_ns AS audio_modified_ns,im.file_path AS image_path,im.file_size AS image_size,im.modified_ns AS image_modified_ns FROM songs s JOIN audio_features a ON a.song_id=s.id AND a.status='complete' LEFT JOIN song_metadata m ON m.song_id=s.id JOIN song_files af ON af.song_id=s.id AND af.file_type='audio' JOIN song_files im ON im.song_id=s.id AND im.file_type='video_image' WHERE s.id=?''',(item['song_id'],)).fetchone()
            if row is None: raise ValueError('Missing analysis or source: '+item['local_title'])
            t=dict(row); lang=(t.pop('language') or '').casefold(); lyrics=t.pop('lyrics_text') or ''
            if korean(t['title']) or korean(lyrics) or 'korean' in lang or korean(lang): excluded.append(t['title']); continue
            if t['title'] != 'Almost Known - My Own Time' and 'english' not in lang and not re.search(r'[A-Za-z]{2,}',lyrics): review.append(t['title']); continue
            t.update(song_id=item['song_id'],is_reference=True,feedback_status='unreviewed'); tracks.append(t)
            if t['title'] == 'Almost Known - My Own Time': print('Included confirmed instrumental:', t['title'])
        if review: raise ValueError('Language requires review: '+', '.join(review))
        if len({t['song_id'] for t in tracks})!=len(tracks): raise ValueError('Duplicate reference')
        revisions=c.execute("SELECT DISTINCT model_revision FROM clap_embeddings WHERE status='complete' AND model_name=?",(tr.MODEL_NAME,)).fetchall()
        if len(revisions)!=1: raise ValueError('Expected one CLAP revision')
        tr.MODEL_REVISION=revisions[0][0]
        features=tr.load_features(c,tracks)
    matrix,_=tr.build_cost_matrix(features); n=len(tracks); k=a.volumes
    lengths=np.array([t['duration_seconds'] for t in tracks]); target=sum(lengths)/k
    # Balanced sizes, duration and within-volume acoustic cohesion.
    caps=[n//k+(i<n%k) for i in range(k)]; sym=(matrix+matrix.T)/2
    def objective(groups):
        return sum(((sum(lengths[g])-target)/target)**2 for g in groups)*4 + sum(float(sym[np.ix_(g,g)].mean()) for g in groups)/k
    rng=random.Random(42); best=None; score=float('inf')
    for _ in range(24):
        ids=list(range(n)); rng.shuffle(ids); groups=[]; pos=0
        for cap in caps: groups.append(ids[pos:pos+cap]); pos+=cap
        value=objective(groups)
        for _ in range(12):
            improved=False
            for i in range(k):
                for j in range(i+1,k):
                    for x in range(len(groups[i])):
                        for y in range(len(groups[j])):
                            groups[i][x],groups[j][y]=groups[j][y],groups[i][x]; v=objective(groups)
                            if v<value-1e-9: value=v; improved=True
                            else: groups[i][x],groups[j][y]=groups[j][y],groups[i][x]
            if not improved: break
        if value<score: best=[g[:] for g in groups]; score=value
    result={'playlist':'Comfort Flow','model_revision':tr.MODEL_REVISION,'excluded':excluded,'volumes':[]}
    for i,g in enumerate(best,1):
        order,cost=tr.optimize_order(matrix[np.ix_(g,g)]); selected=[tracks[g[j]] for j in order]; seconds=sum(t['duration_seconds'] for t in selected)-3*(len(selected)-1)
        result['volumes'].append({'title':f'Comfort Flow — Volume {i}','estimated_seconds':seconds,'transition_cost':cost,'tracks':selected})
        print(f'\nVolume {i}: {len(selected)} tracks | {seconds/60:.2f} min')
        for j,t in enumerate(selected,1): print(f'{j:02d}. {t["title"]}')
    print('\nExcluded:',excluded)
    out=pg.ROOT/'playlists'/f'comfort_flow_plan_{k}.json'; out.write_text(json.dumps(result,ensure_ascii=False,indent=2)); print('Plan:',out)

if __name__=='__main__': main()
