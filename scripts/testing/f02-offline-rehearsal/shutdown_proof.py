"""Parse production-shaped JSON or legacy console diagnostics and bound receipts."""
import json


def objects(messages):
    for line in messages.splitlines():
        _, sep, tail = line.partition('\t')
        parsed = line if line.startswith('{') else tail if sep else ''
        if parsed:
            try:
                yield json.loads(parsed)
            except json.JSONDecodeError:
                continue


def analyze(messages):
    receipts = {}
    for record in objects(messages):
        if not isinstance(record, dict) or record.get('event') != 'qs_apiserver_shutdown/v1':
            continue
        fields = set(record)
        assert fields in ({'event', 'result', 'stage'}, {'event', 'result', 'resource'})
        name = record.get('stage', record.get('resource'))
        assert name not in receipts and record['result'] in ('success', 'failed')
        receipts[name] = record['result']
    diagnostic = [
        row for row in objects(messages) if isinstance(row, dict)
        and row.get('message') in ('Database resource shutdown', 'API shutdown stage',
                                   'Failed to close database connections: ',
                                   'transaction host shutdown incomplete or failed')
    ]
    return receipts, diagnostic


def verify_fault(messages, diagnostic, *, legacy):
    failures = {entry.get('resource'): entry for entry in diagnostic if entry.get('result') == 'failed'}
    assert {'redis/profile/meta_cache', 'redis/profile/static_cache'} <= failures.keys()
    for name in ('meta_cache', 'static_cache'):
        assert 'failed to send closeNotify' in failures['redis/profile/' + name]['error']
    records = [row for row in objects(messages) if isinstance(row, dict)]
    merged = [row.get('message', '') for row in records]
    resources = ('redis/profile/meta_cache', 'redis/profile/static_cache')

    def contains_both_errors(message):
        return all(f'close {resource}:' in message for resource in resources)

    assert any(msg.startswith('Failed to close database connections:') and contains_both_errors(msg)
               for msg in merged), 'missing combined database shutdown error'
    receipts = {row.get('resource', row.get('stage')): row.get('result') for row in records
                if row.get('event') == 'qs_apiserver_shutdown/v1'}
    if legacy:
        assert not receipts, 'legacy API unexpectedly emitted v1 shutdown receipts'
    else:
        assert {name for name, result in receipts.items() if result == 'failed'} == set(resources)

    # Both binaries can exit from the signal handler or return the error from
    # the prepared server. The image identity and v1 receipts distinguish them.
    signal_exit = any(row.get('message') == 'transaction host shutdown incomplete or failed'
                      and type(row.get('exit_code')) is int and row['exit_code'] == 1 for row in records)
    prepared_exit = any(msg.startswith('Failed to run prepared server:') and contains_both_errors(msg)
                        for msg in merged)
    assert signal_exit or prepared_exit, 'missing failure from the signal handler or prepared server'
