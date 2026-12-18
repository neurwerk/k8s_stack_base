import sys, time
from kubernetes import client, config
from kubernetes.client.rest import ApiException

config.load_incluster_config()
core = client.CoreV1Api()

# trust-manager creates the public CA bundle asynchronously.
# Wait up to 30 attempts (150 seconds) for it to exist.
ca_crt = None
for i in range(1, 31):
    try:
        bundle = core.read_namespaced_config_map(
            'monitor-opensearch-ca-bundle', 'infra-cert-manager')
        ca_crt = (bundle.data or {}).get('ca.crt')
        if ca_crt:
            break
    except ApiException as e:
        if e.status != 404:
            raise
    print(f'Waiting for public CA bundle (attempt {i}/30)...', flush=True)
    time.sleep(5)

if not ca_crt:
    print('ERROR: CA certificate not found in infra-cert-manager/monitor-opensearch-ca-bundle after 30 attempts')
    sys.exit(1)

def sync_configmap(name, namespace, allow_create=False):
    try:
        current = core.read_namespaced_config_map(name, namespace)
    except ApiException as e:
        if e.status != 404 or not allow_create:
            raise
        core.create_namespaced_config_map(
            namespace,
            client.V1ConfigMap(
                metadata=client.V1ObjectMeta(name=name, namespace=namespace),
                data={'ca.crt': ca_crt}))
        print(f'Created ConfigMap {namespace}/{name}')
        return
    if (current.data or {}).get('ca.crt') != ca_crt:
        core.patch_namespaced_config_map(
            name, namespace, {'data': {'ca.crt': ca_crt}})
        print(f'Updated ConfigMap {namespace}/{name}')

sync_configmap('monitor-opensearch-ca-trust', 'monitor-opensearch', True)
sync_configmap('monitor-fluent-bit-shared-opensearch-ca', 'monitor-fluent-bit')
sync_configmap('frontend-studio-shared-opensearch-ca', 'frontend-studio')
print('CA certificate synced to all trust-bundle ConfigMaps')
