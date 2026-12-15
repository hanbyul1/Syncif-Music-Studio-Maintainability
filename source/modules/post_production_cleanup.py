"""Opt-in, one-shot cleanup after successful registration and manager unlock."""
import storage_cleanup as cleanup


def run(manager, job):
    config = manager.read(job/'configuration.json')
    if config.get('cleanup_duplicates') is not True:
        return
    state = manager.read(job/'state.json')
    stages = state.get('stages', {})
    if stages.get('register') != 'COMPLETED' or any(v != 'COMPLETED' for v in stages.values()):
        return
    record = job/'post_cleanup.json'
    # Never automatically retry an interrupted or failed deletion.
    if record.exists():
        return
    result = {'state':'running', 'started_at':manager.now()}
    manager.save(record, result)
    try:
        output = state['outputs']['register']
        if manager.digest(output['path']) != output['sha256']:
            raise ValueError('Registered checkpoint changed')
        pid = manager.read(output['path'])['video_production_id']
        if not manager.valid_id(pid) or manager.registry()[pid]['publication'] != output['path']:
            raise ValueError('Registration identity mismatch')
        result['production_id'] = pid
        report = cleanup.scan()
        rows = cleanup.select(report, group='duplicates', production_id=pid)
        if not rows:
            result.update(state='skipped', reason='No eligible duplicate media; inspect Storage Cleanup for exclusions')
        else:
            outcome = cleanup.execute(rows, confirm=True)
            result.update(state=outcome['state'], files_removed=len(outcome['removed']), logical_bytes_removed=outcome['logical_bytes_removed'])
    except Exception as e:
        result.update(state='failed', error=str(e))
    finally:
        result['finished_at'] = manager.now()
        manager.save(record, result)
    print('POST-PRODUCTION CLEANUP:', result['state'], flush=True)
    if result.get('error'):
        print(result['error'], flush=True)
    return result
