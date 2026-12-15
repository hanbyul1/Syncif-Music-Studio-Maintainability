"""Presentation-only helpers for saved YouTube records."""
from datetime import datetime
from zoneinfo import ZoneInfo
import re

def time_label(value, empty='Not Checked'):
    if not value: return empty
    try:
        d=datetime.fromisoformat(value)
        if d.tzinfo is None: return str(value)
        return d.astimezone(ZoneInfo('America/Detroit')).strftime('%Y-%m-%d %I:%M %p %Z')
    except (ValueError,TypeError): return str(value)

def label(value):
    return str(value).replace('_',' ').title() if value is not None and value!='' else 'Unknown'

def status_rows(data):
    return [{'Status':k,'Value':v} for k,v in [
        ('Upload','Completed' if data.get('Upload')=='uploaded' else label(data.get('Upload'))),
        ('Publishing',label(data.get('Publishing'))),('Processing',label(data.get('Processing'))),
        ('Visibility',label(data.get('Visibility'))),('Scheduled publication',time_label(data.get('Scheduled'),'None recorded')),
        ('Video ID',data.get('Video ID') or 'Not Assigned'),('Last checked',time_label(data.get('Checked'))),
        ('Differences',data.get('Differences') or ('None Reported' if data.get('Checked') else 'Not Checked'))]]

def options_rows(o, playlists=()):
    names={p['id']:p['title'] for p in playlists}
    def yes(k): return 'Yes' if o.get(k) is True else 'No' if o.get(k) is False else 'Not recorded'
    return [{'Setting':k,'Value':v} for k,v in [
        ('Visibility',label(o.get('visibility'))),('Scheduled publication',time_label(o.get('publish_at'),'Not scheduled')),
        ('Existing playlists',', '.join(names.get(p,p) for p in o.get('playlists',[])) or 'None'),
        ('New playlist',o.get('new_title') or 'None'),('New playlist visibility',label(o.get('new_visibility')) if o.get('new_title') else 'Not applicable'),
        ('Made for kids',yes('kids')),('Synthetic content disclosed',yes('synthetic')),('Notify subscribers (requested)',yes('notify')),
        ('Thumbnail','Selected image' if o.get('thumbnail') else 'No custom thumbnail requested')]]

def stage_rows(current,p):
    o=p.get('options',{}); new=bool(o.get('new_title')); targets=set(o.get('playlists',[])); new_id=p.get('new_id')
    if new_id: targets.add(new_id)
    def done(v): return 'Completed' if v else 'Pending'
    return [{'Stage':k,'Status':v} for k,v in [
        ('Video upload',done(current.get('state')=='uploaded')),
        ('Thumbnail',done(p.get('thumbnail_done')) if o.get('thumbnail') else 'Not requested'),
        ('Create playlist',('Completed' if new_id else 'Review required' if p.get('creating') else 'Pending') if new else 'Not requested'),
        ('Add to playlists',done(targets<=set(p.get('added',[])) and (not new or new_id)) if targets or new else 'Not requested'),
        ('Apply visibility',done(p.get('visibility_done')))]]

def display_status(st,data):
    st.table(status_rows(data))
    url=data.get('URL')
    if isinstance(url,str) and re.fullmatch(r'https://www\.youtube\.com/watch\?v=[A-Za-z0-9_-]{11}',url):
        st.link_button('Open on YouTube',url)
    with st.expander('Technical details — recorded status'):
        st.json(data)
