"""User-facing controls for YouTube management operations."""
PLAYLIST = {
    'edit': ('Save Playlist Details', 'I authorize saving this playlist title and description.', 'Playlist Details Saved and Verified'),
    'visibility': ('Change Playlist Visibility', 'I authorize changing this playlist’s visibility.', 'Playlist Visibility Verified'),
    'remove': ('Remove Selected Volume', 'I authorize removing this volume from the playlist (not deleting the video).', 'Volume Removed from Playlist and Verified'),
    'reconcile': ('Verify Creation Record', None, 'Playlist Creation Record Verified'),
}
VOLUME = {
    'create': ('Create Playlist', 'I authorize creating this YouTube playlist.', 'Playlist Created and Verified'),
    'add': ('Add Selected Volumes', 'I authorize adding the selected volumes to this playlist.', 'Volumes Added to Playlist and Verified'),
    'order': ('Save Playlist Order', 'I authorize setting the playlist order to the selected volume order.', 'Playlist Order Verified'),
    'visibility': ('Change Video Visibility', 'I authorize changing the visibility of the selected videos.', 'Video Visibility Verified'),
}

def volume_controls(op, visibility=None):
    if op == 'visibility' and visibility == 'scheduled':
        return ('Schedule Publication', 'I authorize scheduling publication of the selected videos at the specified time.', 'Publication Schedule Verified')
    return VOLUME[op]
