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


def verify_fault(messages, diagnostic):
    failures = {entry.get('resource'): entry for entry in diagnostic if entry.get('result') == 'failed'}
    assert {'redis/profile/meta_cache', 'redis/profile/static_cache'} <= failures.keys()
    for name in ('meta_cache', 'static_cache'):
        assert 'failed to send closeNotify' in failures['redis/profile/' + name]['error']
    merged = [row.get('message', '') for row in objects(messages) if isinstance(row, dict)]
    assert any('transaction host shutdown incomplete or failed' in msg for msg in merged)
    assert any(msg.startswith('Failed to close database connections:')
               and 'close redis/profile/meta_cache:' in msg and 'close redis/profile/static_cache:' in msg
               for msg in merged)
