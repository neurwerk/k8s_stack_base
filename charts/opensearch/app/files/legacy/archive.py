import os, sys, requests
base_url = os.environ['OPENSEARCH_INTERNAL_URL'].rstrip('/')
auth = (os.environ['OPENSEARCH_ADMIN_USER'], os.environ['OPENSEARCH_ADMIN_PASSWORD'])
repo_name = os.environ['ARCHIVE_REPO_NAME']

def archive_request(operation, send, path, **options):
    try:
        return send(base_url + path, auth=auth, verify='/certs/ca.crt', **options)
    except Exception:
        sys.exit(f'ERROR: {operation} failed (transport_error)')

print('Registering snapshot repository...')
body = {
    'type': 's3',
    'settings': {
        'bucket': os.environ['ARCHIVE_BUCKET'],
        'region': 'us-east-1',
        'endpoint': os.environ['ARCHIVE_ENDPOINT'],
        'protocol': 'http',
        'path_style_access': 'true',
        'server_side_encryption_type': 'bucket_default',
        'max_snapshot_bytes_per_sec': '40mb',
        'max_restore_bytes_per_sec': '40mb'
    }
}
resp = archive_request(
    'Repository registration', requests.put, f'/_snapshot/{repo_name}', json=body, timeout=30
)
if resp.status_code not in (200, 201):
    sys.exit(f'ERROR: Failed to register repository (HTTP {resp.status_code})')
print(f'Repository registered (HTTP {resp.status_code})')

# Create ISM policy (idempotent: PUT returns 200 if already exists).
print('Creating ISM policy fluent-bit-archive...')
hot_days = os.environ['ARCHIVE_HOT_DAYS']
policy_path = '/_plugins/_ism/policies/fluent-bit-archive'
body = {
    'policy': {
        'description': f'Snapshot and delete fluent-bit indices after {hot_days} days',
        'default_state': 'hot',
        'states': [
            {
                'name': 'hot',
                'actions': [],
                'transitions': [{
                    'state_name': 'snapshot',
                    'conditions': {'min_index_age': hot_days + 'd'}
                }]
            },
            {
                'name': 'snapshot',
                'actions': [{
                    'retry': {'count': 3, 'backoff': 'exponential', 'delay': '1m'},
                    'snapshot': {
                        'repository': repo_name,
                        'snapshot': 'arch-{{ctx.index}}'
                    }
                }],
                'transitions': [{
                    'state_name': 'delete',
                    'conditions': {'min_index_age': hot_days + 'd'}
                }]
            },
            {
                'name': 'delete',
                'actions': [{'delete': {}}],
                'transitions': []
            }
        ],
        'ism_template': {
            'index_patterns': ['fluent-bit-*'],
            'priority': 100
        }
    }
}
resp = archive_request('Policy creation', requests.put, policy_path, json=body, timeout=30)
if resp.status_code == 409:
    print(f'ISM policy fluent-bit-archive already exists (HTTP 409), updating...')
    # Delete and recreate to avoid version-conflict on re-runs
    resp_del = archive_request('Policy deletion', requests.delete, policy_path, timeout=30)
    if resp_del.status_code not in (200, 201):
        print(f'WARNING: Could not delete existing policy (HTTP {resp_del.status_code})')
    resp = archive_request('Policy update', requests.put, policy_path, json=body, timeout=30)
if resp.status_code not in (200, 201):
    sys.exit(f'ERROR: Failed to create ISM policy (HTTP {resp.status_code})')
print(f'ISM policy fluent-bit-archive created (HTTP {resp.status_code})')

# Attach ISM policy to existing fluent-bit indices (idempotent).
print('Attaching ISM policy to existing fluent-bit-* indices...')
resp = archive_request(
    'Policy attachment', requests.post, '/_plugins/_ism/add/fluent-bit-*',
    json={'policy_id': 'fluent-bit-archive'}, timeout=60
)
if resp.status_code not in (200, 201):
    sys.exit(f'ERROR: Failed to attach ISM policy (HTTP {resp.status_code})')
try:
    result = resp.json()
except ValueError:
    sys.exit(f'ERROR: Policy attachment failed (HTTP {resp.status_code}, invalid_response)')
if isinstance(result, dict) and result.get('failures') is True:
    print(f'WARNING: ISM policy attachment reported failures (HTTP {resp.status_code})')
else:
    print(f'ISM policy attachment completed (HTTP {resp.status_code})')
