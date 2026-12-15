"""Manual Trending workspace; scheduling is deliberately separate."""
import json
from datetime import datetime
from trending_manager import STATE, run


def load(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def history():
    return [r for p in sorted((STATE/'history').glob('*.json'), reverse=True)
            if isinstance(r := load(p, None), dict)]


def local_time(value):
    try:
        return datetime.fromisoformat(value).astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')
    except (ValueError, TypeError):
        return 'Never'


def ranking_rows(ids, ranked):
    lookup = {v['id']: v for v in ranked}
    return [{'Rank': i, 'Title': lookup.get(vid, {}).get('title', vid),
             'Views': lookup.get(vid, {}).get('views'), 'Video ID': vid}
            for i, vid in enumerate(ids, 1)]


def changes(record, ranked):
    before, target = record.get('before', []), record.get('target', [])
    titles = {v['id']: v['title'] for v in ranked}
    return [{'Title': titles.get(v, v), 'Previous rank': before.index(v)+1 if v in before else None,
             'New rank': target.index(v)+1 if v in target else None}
            for v in dict.fromkeys(target+before) if v not in before or v not in target or before.index(v)!=target.index(v)]


def render(st, root):
    st.subheader('Trending Manager')
    st.caption('SYNCIF · Top 50 public videos of at least 120 seconds · cumulative views')
    last = load(STATE/'last_success.json', {})
    st.metric('Last successful update', local_time(last.get('time')))
    from trending_scheduler import config, save, loaded, next_due
    from datetime import time
    with st.expander('Automatic update', expanded=True):
        c = config()
        try:
            active = loaded()
            st.caption('LaunchAgent: '+('loaded' if active else 'not loaded'))
        except Exception as exc:
            st.warning(str(exc))
        enabled = st.checkbox('Enable automatic update', value=c['enabled'])
        when = st.time_input('Daily local time', value=time(c['hour'], c['minute']))
        if st.button('Save schedule'):
            try:
                save(enabled, when.hour, when.minute)
                st.rerun()
            except Exception as exc: st.error(str(exc))
        if c['enabled']: st.caption('Next scheduled time: '+next_due(c).strftime('%Y-%m-%d %H:%M'))
        attempt = load(STATE/'scheduler_attempt.json', {})
        if attempt: st.json(attempt)
        st.caption('Missed updates are checked every 15 minutes while logged in. Failed attempts are not repeated automatically that day.')
    a,b = st.columns(2)
    preview = a.button('Refresh / Preview Ranking')
    confirmed = b.checkbox('Confirm changes to Trending only')
    apply = b.button('Update Now', disabled=not confirmed)
    if preview or apply:
        status = st.empty()
        try:
            ranked, record = run(apply, lambda msg: status.info(msg))
            status.success('Update verified' if apply else 'Preview complete — no playlist changes')
            st.session_state['trending_snapshot'] = (ranked, record)
        except Exception as exc:
            status.error(f'Trending operation failed: {exc}')
            st.session_state.pop('trending_snapshot', None)
    records = history()
    snapshot = st.session_state.get('trending_snapshot')
    if snapshot:
        ranked, record = snapshot
        st.success('OAuth connection verified during this operation')
        st.caption('Snapshot: '+local_time(record.get('time')))
        current = record.get('actual', record.get('before', []))
        st.subheader('Current Trending (last observed)')
        st.dataframe(ranking_rows(current, ranked), hide_index=True)
        st.subheader('Preview Ranking')
        st.dataframe(ranking_rows(record['target'], ranked), hide_index=True)
        st.subheader('Preview Changes / Applied Changes')
        rows = changes(record, ranked)
        if rows: st.dataframe(rows, hide_index=True)
        else: st.info('No ranking changes')
    else:
        st.info('Refresh to verify OAuth and load current rankings.')
    st.subheader('Update History')
    if records:
        st.dataframe([{'Time':local_time(r.get('time')), 'Mode':r.get('mode'), 'Status':r.get('status'),
                       'Operations':len(r.get('operations', [])), 'Error':r.get('error','')} for r in records[:100]], hide_index=True)
        with st.expander('Latest operation details'):
            st.json(records[0])
    else: st.info('No history yet')
