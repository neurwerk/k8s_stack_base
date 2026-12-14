"""Reconcile only chart-approved native registrations; never platform grants."""

from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
import hashlib
import json
import re


class SetupError(Exception):
    """Only explicit, credential-free messages may reach Job logs."""


def config_hash(spec):
    # A resolved gateway ID is output, not a change to the approved definition.
    definition = {key: value for key, value in spec.items() if key != "gateway_id"}
    return hashlib.sha256(json.dumps(definition, sort_keys=True).encode()).hexdigest()


def matches_previous(spec, previous):
    return (previous.get("approved_config_hash") == config_hash(spec)
            and spec.get("gateway_id") in (None, previous.get("gateway_id"))
            and spec["server_id"] == previous.get("server_id"))


def require(ok, message):
    if not ok:
        raise SetupError(message)


def address(url, exact=False):
    p = urlsplit(url)
    require(p.scheme in {"http", "https"} and p.hostname and not p.username
            and not p.password and not p.query and not p.fragment, "Invalid registration address")
    host = p.hostname.lower()
    if p.port and (p.scheme, p.port) not in {("http", 80), ("https", 443)}:
        host += f":{p.port}"
    return urlunsplit((p.scheme, host, p.path if exact else p.path.rstrip("/"), "", ""))


def catalog(api, kind):
    rows = api.request("GET", f"/{kind}?include_inactive=true&limit=0")
    require(isinstance(rows, list), "Native catalog response is not a list")
    return rows


def empty(value):
    return value in (None, "", [], {})


def owned(row, spec, team, owner, description):
    expected = {"name": "neurwerk-contextforge-" + spec["id"], "description": description,
                "teamId": team, "ownerEmail": owner, "createdBy": owner,
                "visibility": spec["visibility"]}
    require(all(row.get(k) == v for k, v in expected.items()), "Registration ownership conflict")


def native_oauth(spec):
    oauth = spec["oauth"]
    method = oauth.get("token_endpoint_auth_method", "client_secret_post")
    require(method in {"none", "client_secret_post", "client_secret_basic"} and oauth["pkce"] is True,
            "Invalid OAuth token authentication method or PKCE")
    if method == "none":
        require("client_secret_ref" not in oauth, "Public OAuth clients must not reference a secret")
    else:
        require(oauth.get("client_secret_ref") == {"name": "contextforge-oauth-apps", "key": spec["id"]},
                "Invalid OAuth Secret reference")
    config = {k: v for k, v in oauth.items() if k not in {"client_secret_ref", "pkce"}} | {
        "grant_type": "authorization_code"}
    if "expected_token_audience" in config:
        # ContextForge uses resource as its configured (blocking) audience even
        # when omit_resource suppresses it on authorize, exchange and refresh.
        config["resource"] = config.pop("expected_token_audience")
    return config


def check_gateway(row, spec, team, owner, marker):
    owned(row, spec, team, owner, marker)
    require(re.fullmatch(r"[0-9a-f]{32}", row["id"]), "Invalid native gateway ID")
    require(not spec.get("gateway_id") or row["id"] == spec["gateway_id"], "Gateway ID conflict")
    require(row.get("enabled") is True
            and row.get("gatewayMode") == "cache" and row.get("transport") == spec["transport"]
            and address(row["url"], True) == address(spec["upstream_url"], True),
            "Conflicting or inactive native gateway")
    forbidden = ["authValue", "authHeaders", "authHeadersUnmasked", "authUsername", "authPassword",
                 "authPasswordUnmasked", "authToken", "authTokenUnmasked", "authHeaderKey",
                 "authHeaderValue", "authHeaderValueUnmasked", "authQueryParamKey",
                 "authQueryParamValueMasked", "passthroughHeaders", "clientCert", "clientKey",
                 "identityPropagation"]
    require(all(empty(row.get(k)) for k in forbidden), "Unexpected native credential or identity injection")
    if spec.get("oauth"):
        expected = native_oauth(spec)
        actual = row.get("oauthConfig")
        public = expected.get("token_endpoint_auth_method") == "none"
        require(row.get("authType") == "oauth" and isinstance(actual, dict)
                and set(actual) == (set(expected) if public else set(expected) | {"client_secret"})
                and all(actual.get(k) == v for k, v in expected.items())
                and (public or (isinstance(actual.get("client_secret"), str) and actual["client_secret"])),
                "Conflicting OAuth app metadata; refusing to rotate or overwrite")
    else:
        require(row.get("authType") in (None, "", "none") and empty(row.get("oauthConfig")),
                "Upstream authentication conflict")


def tool_id(row, gateway, spec, team, owner, *, previous_url=None):
    require(row.get("gatewayId") == gateway["id"] and row.get("teamId") == team
            and row.get("ownerEmail") == owner and row.get("visibility") == spec["visibility"]
            and row.get("integrationType") == "MCP"
            and address(row["url"], True) in (address(spec["upstream_url"], True), previous_url),
            "Cross-integration tool association")
    require(all(empty(row.get(k)) for k in ("headers", "auth", "headerMapping", "pluginChainPre", "pluginChainPost")),
            "Unexpected tool credential, header or plugin")
    require(re.fullmatch(r"[0-9a-f]{32}", row["id"]), "Invalid native tool ID")
    return row["id"]


def members(api, server, gateway, spec, team, owner, marker, server_owner=None, *, previous_url=None):
    owned(server, spec, team, server_owner or owner, marker + "/" + gateway["id"])
    require(server.get("id") == spec["server_id"]
            and isinstance(server.get("enabled"), bool)
            and server.get("oauthEnabled") is False and empty(server.get("oauthConfig"))
            and all(server.get(k) == [] for k in ("associatedResources", "associatedPrompts", "associatedA2aAgents")),
            "Conflicting server state or non-tool associations")
    rows = api.request("GET", f"/servers/{spec['server_id']}/tools?include_inactive=true")
    ids = [tool_id(row, gateway, spec, team, owner, previous_url=previous_url) for row in rows]
    active = {row["id"] for row in rows if row.get("enabled") is True}
    require(len(ids) == len(set(ids)) and set(server["associatedToolIds"]) == active,
            "Native server membership views disagree")
    for kind in ("resources", "prompts"):
        require(api.request("GET", f"/servers/{spec['server_id']}/{kind}?include_inactive=true") == [],
                "Non-tool server associations are unsupported")
    return set(ids)


def migrate_hostname(api, migration, gateway, server, spec, team, owner, marker, server_owner):
    """Only qualify an existing public OAuth hostname; never recreate or publish tools."""
    old, new = migration["fromUrl"], migration["toUrl"]
    source, target = urlsplit(old), urlsplit(new)
    oauth = spec.get("oauth") or {}
    require(server and gateway and gateway["id"] == migration["gatewayId"]
            and spec["server_id"] == migration["serverId"] and spec["upstream_url"] == new
            and spec["authentication_model"] == "individual-authentication"
            and oauth.get("token_endpoint_auth_method") == "none"
            and source.scheme == target.scheme == "https"
            and re.fullmatch(r"[a-z0-9][a-z0-9-]*", source.hostname or "")
            and (target.hostname or "").startswith(source.hostname + ".")
            and target.hostname == urlsplit(oauth.get("issuer", "")).hostname
            and address(old, True) == old and address(new, True) == new
            and source.port == target.port and source.path == target.path,
            "Hostname migration does not match the approved public OAuth registration")
    require(gateway["url"] in (old, new), "Unexpected native gateway URL for hostname migration")
    check_gateway(gateway, dict(spec, upstream_url=gateway["url"]), team, owner, marker)

    def verified_tools(current_gateway, current_server, previous_url):
        require(members(api, current_server, current_gateway, spec, team, owner, marker, server_owner,
                        previous_url=previous_url) == set(migration["publishedToolIds"]),
                "Published tool membership changed during hostname migration")
        rows = api.request("GET", f"/tools?gateway_id={current_gateway['id']}&include_inactive=true&limit=0")
        require(isinstance(rows, list), "Expected native tool list for hostname migration")
        ids = [tool_id(row, current_gateway, spec, team, owner, previous_url=previous_url) for row in rows]
        require(len(ids) == len(set(ids)) and set(ids) == set(migration["toolIds"]),
                "Gateway tools changed during hostname migration")
        return rows

    rows = verified_tools(gateway, server, old)
    if gateway["url"] == old:
        api.request("PUT", "/gateways/" + gateway["id"], {"url": new})
    for row in rows:
        if row["url"] == old:
            api.request("PUT", "/tools/" + row["id"], {"url": new})
    gateway = api.request("GET", "/gateways/" + migration["gatewayId"])
    check_gateway(gateway, dict(spec, gateway_id=migration["gatewayId"]), team, owner, marker)
    server = api.request("GET", "/servers/" + migration["serverId"])
    verified_tools(gateway, server, None)
    return gateway


def reconcile(api, specs, team, owner, previous=None, studio=None, oauth_records=None, hostname_migration=None):
    """Yield each provider for immediate projection before starting the next."""
    previous = previous or {}
    if hostname_migration:
        require(any(s["id"] == hostname_migration["id"] for s in specs),
                "Hostname migration registration is not selected")
    for values in ([s["id"] for s in specs], [s["server_id"] for s in specs],
                   [address(s["upstream_url"]) for s in specs]):
        require(len(values) == len(set(values)), "Duplicate registration identity or upstream")
    for spec in specs:
        try:
            old = previous.get(spec["id"], {})
            if old:
                require(spec["server_id"] == old["server_id"]
                        and spec.get("gateway_id") in (None, old["gateway_id"]),
                        "Previously published native mapping changed")
                # Alias verification still rejects a replacement gateway with the same name.
                spec = dict(spec, gateway_id=old["gateway_id"])
            record = (oauth_records or {}).get(spec["id"])
            migration = hostname_migration if hostname_migration and hostname_migration["id"] == spec["id"] else None
            result = reconcile_one(api, spec, team, owner, studio=studio,
                                   oauth_record=record, applied=old.get("oauth_revision", 0),
                                   hostname_migration=migration)
            if record:
                result["oauth_revision"] = record["revision"]
        except Exception as exc:
            # No response bodies or exception messages may enter publication data.
            old = previous.get(spec["id"], {})
            result = {"id": spec["id"], "state": "error",
                      "error_code": "verification-failed" if isinstance(exc, SetupError) else "provider-unavailable"}
            if matches_previous(spec, old):
                result.update({key: old[key] for key in ("gateway_id", "server_id", "approved_config_hash")})
        yield result


def reconcile_one(api, spec, team, owner, studio=None, oauth_record=None, applied=0, hostname_migration=None):
    require(studio is not None and spec.get("studio_managed") is True and spec["visibility"] == "public",
            "Studio requires a managed private-ingress server")
    alias = "neurwerk-contextforge-" + spec["id"]
    marker = f"neurwerk-contextforge/{spec['provider']}/{spec['id']}/{spec['authentication_model']}/studio-v1"
    require(spec["authentication_model"] in {"no-authentication", "shared-authentication", "individual-authentication"},
            "Unsupported authentication model")
    require(bool(spec.get("oauth")) == (spec["authentication_model"] == "individual-authentication"),
            "Individual authentication requires approved OAuth app metadata")
    require(re.fullmatch(r"[0-9a-f]{32}", spec["server_id"]), "Invalid server ID")
    require(spec["approved_tools"] and len(spec["approved_tools"]) == len(set(spec["approved_tools"])),
            "Explicit unique tool approval is required")
    gateways = catalog(api, "gateways")
    matches = [g for g in gateways if g.get("name") == alias or g.get("id") == spec.get("gateway_id")]
    require(len(matches) <= 1, "Conflicting native gateway alias or ID")
    gateway = matches[0] if matches else None
    require(gateway is not None or not spec.get("gateway_id"), "Configured gateway ID is absent")
    require(not any(address(g["url"]) == address(spec["upstream_url"]) and g is not gateway for g in gateways),
            "Upstream already belongs to another gateway")
    servers = [s for s in catalog(api, "servers") if s.get("id") == spec["server_id"] or s.get("name") == alias]
    require(len(servers) <= 1 and all(s["id"] == spec["server_id"] for s in servers), "Server alias or ID conflict")
    server = servers[0] if servers else None
    server_api, server_owner = studio
    require(server is None or gateway is not None, "Server lost its gateway; refusing to replace")
    approved_hash = config_hash(spec)
    changed = oauth_record is not None and oauth_record["revision"] > applied
    if oauth_record:
        require(oauth_record["revision"] >= applied, "Stale OAuth application revision")
        require(oauth_record["clientId"], "OAuth client ID required")
        spec = dict(spec, oauth=dict(spec["oauth"], client_id=oauth_record["clientId"]))
    elif spec.get("oauth_app_binding") and not spec["oauth"].get("client_id"):
        raise SetupError("OAuth client ID required")
    if hostname_migration:
        gateway = migrate_hostname(api, hostname_migration, gateway, server, spec, team, owner, marker, server_owner)
        # The migration verified the exact public OAuth settings, including the current app ID.
        changed = False
    current = (gateway or {}).get("oauthConfig") or {}
    add_resource = oauth_record and "resource" in spec["oauth"] and "resource" not in current
    adopt_audience = "expected_token_audience" in (spec.get("oauth") or {}) and "omit_resource" not in current
    if gateway is not None and (changed or add_resource or adopt_audience):
        previous_oauth = dict(spec["oauth"])
        if changed:
            previous_oauth["client_id"] = current.get("client_id")
        if adopt_audience:
            previous_oauth.pop("expected_token_audience")
            previous_oauth.pop("omit_resource")
            # Only the verified old Asana resource (or no resource) may migrate.
            previous_oauth["resource"] = "https://mcp.asana.com/v2"
        if add_resource or (adopt_audience and "resource" not in current):
            previous_oauth.pop("resource")
        check_gateway(gateway, dict(spec, oauth=previous_oauth), team, owner, marker)
        if server:
            members(api, server, gateway, spec, team, owner, marker, server_owner)
        oauth = native_oauth(spec)
        if oauth.get("token_endpoint_auth_method") != "none":
            if adopt_audience and not changed:
                # GatewayRead's masked value tells GatewayUpdate to retain the stored secret.
                oauth["client_secret"] = current["client_secret"]
            else:
                require(bool(oauth_record["clientSecret"]), "Missing OAuth app credential")
                oauth["client_secret"] = oauth_record["clientSecret"]
        api.request("PUT", "/gateways/" + gateway["id"], {"oauth_config": oauth})
        gateway = api.request("GET", "/gateways/" + gateway["id"])
    if gateway is None:
        payload = {"name": alias, "description": marker, "url": spec["upstream_url"],
                   "transport": spec["transport"], "auth_type": "none", "passthrough_headers": [],
                   "gateway_mode": "cache", "team_id": team, "visibility": spec["visibility"]}
        if spec.get("oauth"):
            oauth = native_oauth(spec)
            if oauth.get("token_endpoint_auth_method") != "none":
                secret = oauth_record["clientSecret"] if oauth_record else Path("/oauth-apps", spec["id"]).read_text()
                require(secret.strip() and len(secret) <= 16384 and not any(ord(c) < 32 for c in secret),
                        "Invalid OAuth app credential; value hidden")
                oauth["client_secret"] = secret
                secret = ""
            payload.update(auth_type="oauth", oauth_config=oauth)
        try:
            api.request("POST", "/gateways", payload)
        finally:
            payload.clear()
        matches = [g for g in catalog(api, "gateways") if g.get("name") == alias]
        require(len(matches) == 1, "Gateway creation not confirmed; retry same alias")
        gateway = matches[0]
    check_gateway(gateway, spec, team, owner, marker)
    actual = members(api, server, gateway, spec, team, owner, marker, server_owner) if server else set()
    # Studio's database/native membership are authoritative after initialization.
    desired = actual
    if server is None:
        server_api.request("POST", "/servers", {"server": {"id": spec["server_id"], "name": alias,
                    "description": marker + "/" + gateway["id"], "associated_tools": sorted(desired),
                    "associated_resources": [], "associated_prompts": [], "associated_a2a_agents": [],
                    "team_id": team, "visibility": spec["visibility"]},
                    "team_id": team, "visibility": spec["visibility"]})
    server = api.request("GET", "/servers/" + spec["server_id"])
    require(members(api, server, gateway, spec, team, owner, marker, server_owner) == desired, "Server tool verification failed")
    return {"id": spec["id"], "gateway_id": gateway["id"], "server_id": spec["server_id"],
            "approved_config_hash": approved_hash,
            "setup_mode": "studio-v1",
            "state": "pending-discovery", "error_code": None}
