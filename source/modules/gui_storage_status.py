"""Read-only storage and publishing summary for production views."""
import shutil
from pathlib import Path
import storage_manager as sm
from gui_storage import status
from youtube_publication_history import row as youtube_row
from gui_publication_display import label

def summary(pid):
    result={'Local':'Unknown','Archive':'Unknown','Local GiB':None,'Archive GiB':None,'Storage detail':''}
    try:
        inv=sm.inventory(pid)
        files=inv['files']; online=inv['archive_connected']
        result.update({'Local':status(files,'local_bytes'),'Archive':status(files,'archive_bytes',online),
                       'Local GiB':round(sum(f['local_bytes'] or 0 for f in files)/1024**3,2),
                       'Archive GiB':round(sum(f['archive_bytes'] or 0 for f in files)/1024**3,2) if online else None})
    except Exception as e:
        result['Storage detail']=str(e)
    try:
        y=youtube_row(pid)
        result.update({'YouTube':label(y['Upload']),'Publishing':label(y['Publishing']),'Visibility':label(y['Visibility']),'Processing':label(y['Processing'])})
    except Exception:
        result.update({'YouTube':'Unknown','Publishing':'Unknown','Visibility':'Unknown','Processing':'Unknown'})
    return result

def archive_free():
    try:
        sm.connection()
        return round(shutil.disk_usage(sm.ARCHIVE).free/1024**3,2)
    except Exception:
        return None

def display(st,pid):
    s=summary(pid)
    c=st.columns(3)
    c[0].metric('Local media',s['Local']); c[1].metric('Archive media',s['Archive']); c[2].metric('YouTube upload',s['YouTube'])
    if s['Storage detail']: st.warning(s['Storage detail'])
    if s['Local']!='Available' and s['Archive']=='Available':
        st.info('Media is archived. Restore using Storage Manager to play or upload local files. Production records remain local.')
    elif s['Archive']=='Disconnected':
        st.info('Time Capsule is disconnected; archive availability cannot be checked.')
    st.caption('Storage status reflects file presence, not a new checksum verification. YouTube status is last recorded.')
    return s
