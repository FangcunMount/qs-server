"""Recompute the candidate and six-service isolation evidence from the original files."""
from hashlib import file_digest
import json
from pathlib import Path
import subprocess
from shutdown_proof import analyze, verify_fault

root = Path(__file__).resolve().parent
package = root / 'execution-package'
source = '4872f74c51dda1630f9a8256cd0da709f8da5eb0'
stages = ('original', 'candidate', 'rollback', 'fault', 'restored')
slots = {'api', 'worker', 'worker-2', 'worker-3', 'collection', 'collection-2'}
artifact_roles = {'api': 'qs-apiserver', 'worker': 'qs-worker', 'collection': 'collection-server'}


def read(name):
    return json.loads((root / name).read_bytes())


def digest(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


receipt = read('receipt.json')
checker = read('checker-receipt.json')
loaded = read('images-verified-and-loaded.json')
identity = read('execution-package/archive-identity.json')
assert receipt['isolated'] and receipt['loopback_only']
assert receipt['qs_source'] == loaded['source'] == identity['source'] == source
assert receipt['qs_schema_pair']['mysql'] == 111 and receipt['qs_schema_pair']['mongo'] == 44
assert receipt['compose_down'] and all(receipt['existing_objects_unchanged'].values())
docker = ['docker', '--context', 'default']
operation = receipt['operation_id']
for args in (['ps', '-aq', '--filter', f'name={operation}'],
             ['network', 'ls', '-q', '--filter', f'name={operation}'],
             ['volume', 'ls', '-q', '--filter', f'label=com.docker.compose.project={operation}']):
    assert not subprocess.check_output(docker + args, timeout=15).strip()

for name, row in identity['images'].items():
    archived = (package / row['original_zip']).resolve()
    assert root in archived.parents and archived.stat().st_size == row['original_zip_bytes']
    assert digest(archived) == row['original_zip_sha256']
    image=loaded['images'][name]
    assert row['image_config_digest']==image['config_digest']
    assert image['engine_id'] in (row['image_config_digest'],row['archive_manifest'],row['registry_platform_digest'])

runtime = receipt['qs_runtime_rollback']
assert runtime['candidate_source'] == source
assert all(runtime[field] for field in ('database_same_across_handoff', 'original_containers_reused',
    'originals_exited_before_candidate', 'candidate_exited_before_original_restart'))
states = runtime['stages']
assert set(states) == set(stages)
projection = read('production-log-projection.json')
assert receipt['warn_log_projection'] == projection
assert projection['log']['level'] == 'warn' and projection['log']['format'] == 'json'
assert set(receipt['warn_shutdown_runtime']) == set(stages)
for stage, proof in receipt['warn_shutdown_runtime'].items():
    assert proof['configuration_equal'] and proof['api_id'] == states[stage]['containers']['api']
    if stage in ('candidate', 'fault'):
        material = identity['images']['qs-apiserver']
        assert proof['image_id'] in (material['image_config_digest'], material['archive_manifest'],
                                     material['registry_platform_digest'])
        assert proof['binary_sha256'] == material['runtime_files']['/app/qs-apiserver']
assert states['original']['containers'] == states['rollback']['containers'] == states['restored']['containers']
all_ids = [set(states[name]['containers'].values()) for name in ('original','candidate','fault')]
assert all(len(ids) == 6 for ids in all_ids) and len(set.union(*all_ids)) == 18

report = {}
for name in stages:
    state = states[name]
    terminal = receipt['qs_terminal_by_stage'][name]
    assert set(state['simultaneous_ready']) == set(terminal) == slots
    assert all(row['http'] == 200 and row['restart_count'] == 0 for row in state['simultaneous_ready'].values())
    assert all(row['exit'] == int(name=='fault' and slot=='api') and not row['oom_killed'] and not row['error_present']
               for slot, row in terminal.items())
    assert set(state['owners']) == {'qs.mysql', 'qs.mongo'}
    assert set(state['catalogs']) == {'collection', 'collection-2'}
    assert all(row['fixture_count'] == 1 and row['negative_filter_count'] == 0 for row in state['catalogs'].values())
    for slot, image in state['images'].items():
        if name in ('candidate', 'fault'):
            material = identity['images'][artifact_roles[image['role']]]
            assert image['engine_id'] == loaded['images'][artifact_roles[image['role']]]['engine_id']
            assert image['engine_id'] in (material['image_config_digest'],material['archive_manifest'],material['registry_platform_digest'])
            assert image['oci_manifest'] == material['archive_manifest']
        if image['role'] == 'worker':
            assert image['worker_waiting_for_events']
    gate = receipt['admission_drain'][name]
    assert gate['open'] is False and gate['active'] == 0 and gate['forwarded'] == 2 and gate['served_existing'] == [200, 200]
    assert gate['refused'] == 4 and gate['refusals'] == {site:{'GET':503,'POST':503} for site in ('api','collection')}
    report[name] = {'ready': 6, 'api_exit': terminal['api']['exit'], 'gateway_refused': gate['refused'],
                    'gateway_remaining': gate['active'], 'elapsed_seconds': state['elapsed_seconds']}

assert set(receipt['f02_metrics_by_stage']) == set(stages)
for stage, rows in receipt['f02_metrics_by_stage'].items():
    assert len(rows) == 2 and all(value == ([0] if stage in ('candidate','fault') else [])
                                  for value in rows.values())
assert checker['production'] is False and checker['observed_pair']['read_only']
assert set(checker['runs']) == set(stages[1:])
for outgoing, incoming in zip(stages, stages[1:]):
    bridge = checker['runs'][incoming]
    assert bridge['old_api'] == states[outgoing]['containers']['api']
    assert bridge['replacement']['replacement_api'] == states[incoming]['containers']['api']
    assert bridge['old_api_and_checker_overlap'] and bridge['bridge_ready_after_old_exit'] and bridge['checker_exit'] == 0
    for suffix in ('ready-before-api-stop', 'ready-after-api-exit'):
        observe = read(f'{incoming}-{suffix}.json')
        assert observe['no_observed_unresolved'] and observe['available']
        assert not observe['database_ddl'] and not observe['new_sends_enabled']
        assert {item['owner'] for item in observe['owners']} == {'qs.mysql', 'qs.mongo'}

for stage in ('candidate','fault'):
    messages = (root / f'{stage}-qs-api.log').read_text()
    logs, diagnostic = analyze(messages)
    assert len(logs) == 14 and logs == receipt['shutdown_resource_results'][stage]
    failures = {key for key, result in logs.items() if result == 'failed'}
    if stage == 'fault':
        assert failures == {'redis/profile/meta_cache', 'redis/profile/static_cache'}
        verify_fault(messages, diagnostic, legacy=False)
    else:
        assert not failures
    report[stage]['shutdown_items'] = len(logs)
    report[stage]['shutdown_failures'] = sorted(failures)

result = {'source': source, 'operation_id': operation, 'stages': report, 'checker_handoffs': 4,
          'retained_fixtures_equal': True, 'isolated_inventory_unchanged': True,
          'warn_configuration_sha256': projection['configuration_sha256'],
          'normal_shutdown_log_sha256': digest(root / 'candidate-qs-api.log'),
          'fault_shutdown_log_sha256': digest(root / 'fault-qs-api.log'),
          'receipt_sha256': digest(root / 'receipt.json'),
          'checker_receipt_sha256': digest(root / 'checker-receipt.json'),
          'archive_identity_sha256': digest(package / 'archive-identity.json'),
          'offline_plan_sha256': digest(package / 'offline-plan.json')}
(package / 'verification.json').write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
print(json.dumps(result, indent=2))
