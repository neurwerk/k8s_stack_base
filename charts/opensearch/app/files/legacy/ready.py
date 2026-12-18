"""Authenticated readiness for the pinned Tooling image without opensearch-provision."""

import os
import sys
import time

import requests

attempts, interval = (60, 10) if sys.argv[1] == "archive" else (30, 5)
url = os.environ["OPENSEARCH_INTERNAL_URL"].rstrip("/") + "/_cluster/health"
auth = (os.environ["OPENSEARCH_ADMIN_USER"], os.environ["OPENSEARCH_ADMIN_PASSWORD"])
for attempt in range(1, attempts + 1):
    try:
        response = requests.get(url, auth=auth, timeout=10, verify="/certs/ca.crt")
        if 200 <= response.status_code < 300:
            print(f"OpenSearch ready (HTTP {response.status_code})")
            break
        reason = f"HTTP {response.status_code}"
    except Exception:
        reason = "transport_error"
    print(f"Attempt {attempt}/{attempts}: {reason}")
    if attempt == attempts:
        sys.exit(f"ERROR: OpenSearch not ready after {attempts} attempts")
    time.sleep(interval)
