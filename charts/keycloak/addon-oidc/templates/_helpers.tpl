{{- define "addon-oidc.validateAccess" -}}
{{- $a := .Values.authentication -}}
{{- $approval := .Values.clientApproval -}}
{{- $approvedScope := include "addon-oidc.approvedGatewayScope" . | fromJsonArray -}}
{{- if ne ($a.clientType | default "confidential") ($approval.clientType | default "confidential") }}{{ fail "clientApproval must explicitly approve the authentication clientType" }}{{ end -}}
{{- if and (eq ($a.clientType | default "confidential") "public") (not (empty .Values.clientSecret.name)) }}{{ fail "public authentication must not supply clientSecret.name" }}{{ end -}}
{{- $reserved := list "agentgateway" "studio" "keycloak-api-key-bridge" "account" "account-console" "admin-cli" "broker" "realm-management" "security-admin-console" -}}
{{- if or (has $a.clientId $reserved) (and (not (empty .Values.authKeycloak.studioClientId)) (eq $a.clientId .Values.authKeycloak.studioClientId)) }}{{ fail "reserved authentication client ID" }}{{ end -}}
{{- if ne .Release.Namespace "auth-keycloak" }}{{ fail "addon-oidc must run in auth-keycloak" }}{{ end -}}
{{- if or (empty $a.clientId) (ne $a.clientId $approval.clientId) }}{{ fail "clientApproval must explicitly approve the authentication clientId" }}{{ end -}}
{{- if eq $a.clientId "request-capture-reader" -}}
{{- $callback := list "http://127.0.0.1/callback" -}}
{{- if not (and (eq $a.clientType "public") (eq $a.mode "login-only") (not $a.userTokenForwarding) (deepEqual $a.redirectUris $callback) (deepEqual $approval.redirectUris $callback)) }}{{ fail "capture reader requires an explicitly approved public loopback login" }}{{ end -}}
{{- range $field := list "webOrigins" "realmRoles" "audiences" "gatewayPermissions" "postLogoutRedirectUris" -}}
{{- if or (index $a $field) (index $approval $field) }}{{ fail (printf "capture reader must not configure %s" $field) }}{{ end -}}
{{- end -}}
{{- else if or (empty $a.redirectUris) (empty $a.webOrigins) (empty $a.realmRoles) }}{{ fail "authentication requires redirectUris, webOrigins and realmRoles" }}{{ end -}}
{{- range $field := list "redirectUris" "webOrigins" "gatewayPermissions" -}}
{{- range index $a $field -}}
{{- $allowed := index $approval $field -}}
{{- if eq $field "gatewayPermissions" }}{{ $allowed = $approvedScope }}{{ end -}}
{{- if not (has . $allowed) }}{{ fail (printf "authentication %s require exact client approval" $field) }}{{ end -}}
{{- end -}}
{{- end -}}
{{- range $a.realmRoles -}}
{{- if not (has . $approval.realmRoles) }}{{ fail "authentication realmRoles require exact client approval" }}{{ end -}}
{{- end -}}
{{- range $a.audiences -}}
{{- if not (has . $approval.audiences) }}{{ fail "authentication audiences require exact client approval" }}{{ end -}}
{{- end -}}
{{- if hasKey $a "postLogoutRedirectUris" -}}
{{- range $a.postLogoutRedirectUris -}}
{{- if not (has . ($approval.postLogoutRedirectUris | default list)) }}{{ fail "authentication postLogoutRedirectUris require exact client approval" }}{{ end -}}
{{- end -}}
{{- end -}}
{{- range $field := list "redirectUris" "webOrigins" "postLogoutRedirectUris" -}}
{{- $urls := concat (index $a $field | default list) (index $approval $field | default list) -}}
{{- range $url := $urls -}}
{{- if not (and (eq $field "redirectUris") (eq $a.clientType "public") (eq $url "http://127.0.0.1/callback")) -}}
{{- $parsed := urlParse $url -}}
{{- if or (ne $parsed.scheme "https") (empty $parsed.host) (not (empty $parsed.userinfo)) (not (empty $parsed.fragment)) (regexMatch "[[:space:]*\\\\]" $url) }}{{ fail "authentication requires exact HTTPS URLs" }}{{ end -}}
{{- if and (eq $field "webOrigins") (or (not (empty $parsed.path)) (not (empty $parsed.query))) }}{{ fail "webOrigins must not contain a path or query" }}{{ end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if has (first (splitList "." $a.roleClaim)) (list "sub" "aud" "azp" "iss" "exp" "iat" "nbf" "resource_access") }}{{ fail "reserved authentication roleClaim" }}{{ end -}}
{{- if eq $a.mode "login-only" -}}
{{- if or (not (empty $a.gatewayPermissions)) (has "agentgateway" $a.audiences) }}{{ fail "login-only cannot request gateway access" }}{{ end -}}
{{- else -}}
{{- if or (not $a.userTokenForwarding) (not (has "agentgateway" $a.audiences)) }}{{ fail "login+gateway requires explicit app user-token forwarding and agentgateway audience" }}{{ end -}}
{{- end -}}
{{- end -}}

{{- define "addon-oidc.validate" -}}
{{- include "addon-oidc.validateAccess" . -}}
{{- $image := .Values.k8sTools.image -}}
{{- if not (regexMatch "^ghcr.io/neurwerk/k8s-stack-tooling:[0-9]+\\.[0-9]+\\.[0-9]+@sha256:[a-f0-9]{64}$" $image) }}{{ fail "enable only with an explicitly published immutable tooling image" }}{{ end -}}
{{- $version := index (splitList "@" (trimPrefix "ghcr.io/neurwerk/k8s-stack-tooling:" $image)) 0 -}}
{{- if not (semverCompare ">=0.11.1" $version) }}{{ fail "addon-oidc requires tooling >=0.11.1" }}{{ end -}}
{{- if and (eq .Values.authentication.clientId "request-capture-reader") (not (semverCompare ">=0.24.1" $version)) }}{{ fail "role-free capture reader requires tooling >=0.24.1" }}{{ end -}}
{{- if and (eq (.Values.authentication.clientType | default "confidential") "public") (not (semverCompare ">=0.20.0" $version)) }}{{ fail "public authentication requires tooling >=0.20.0 with mandatory PKCE S256" }}{{ end -}}
{{- if and (has "http://127.0.0.1/callback" (concat .Values.authentication.redirectUris .Values.clientApproval.redirectUris)) (not (semverCompare ">=0.22.3" $version)) }}{{ fail "native loopback redirects require tooling >=0.22.3" }}{{ end -}}
{{- if and (hasKey .Values.authentication "postLogoutRedirectUris") (not (semverCompare ">=0.13.6" $version)) }}{{ fail "explicit postLogoutRedirectUris require tooling >=0.13.6" }}{{ end -}}
{{- end -}}

{{- define "addon-oidc.gatewayScope" -}}
{{- $roles := list -}}
{{- if eq .Values.authentication.mode "login+gateway" -}}
{{- range .Values.authentication.gatewayPermissions -}}
{{- $roles = append $roles . -}}
{{- end -}}
{{- end -}}
{{- $roles = concat $roles (include "addon-oidc.derivedMcpScope" . | fromJsonArray) | uniq -}}
{{- $roles | toJson -}}
{{- end -}}

{{- define "addon-oidc.approvedGatewayScope" -}}
{{- concat .Values.clientApproval.gatewayPermissions (include "addon-oidc.derivedMcpScope" . | fromJsonArray) | uniq | toJson -}}
{{- end -}}

{{- define "addon-oidc.derivedMcpScope" -}}
{{- $roles := list -}}
{{- if .Values.clientApproval.mcpScopeFromApprovedBindings -}}
{{- if ne .Values.authentication.mode "login+gateway" }}{{ fail "derived MCP scope requires login+gateway" }}{{ end -}}
{{- $clients := (get .Values "aiGateway" | default dict).approvedOidcClients | default list -}}
{{- if not (kindIs "slice" $clients) }}{{ fail "derived MCP scope requires approvedOidcClients list" }}{{ end -}}
{{- $matches := list -}}
{{- range $client := $clients -}}
{{- if not (kindIs "map" $client) }}{{ fail "invalid approved OIDC client" }}{{ end -}}
{{- if eq $client.clientId $.Values.clientApproval.clientId }}{{ $matches = append $matches $client }}{{ end -}}
{{- end -}}
{{- if ne (len $matches) 1 }}{{ fail "derived MCP scope requires exactly one approved OIDC client" }}{{ end -}}
{{- $bindings := (first $matches).bindings -}}
{{- if not (kindIs "slice" $bindings) }}{{ fail "derived MCP scope requires approved bindings list" }}{{ end -}}
{{- range $binding := $bindings -}}
{{- if not (kindIs "string" $binding) }}{{ fail "approved binding IDs must be strings" }}{{ end -}}
{{- if hasPrefix "mcp-" $binding -}}
{{- if not (regexMatch "^mcp-[a-z][a-z0-9-]*$" $binding) }}{{ fail "invalid approved MCP binding ID" }}{{ end -}}
{{- $role := printf "mcp:%s:invoke" (trimPrefix "mcp-" $binding) -}}
{{- if not (has $role ($.Values.authKeycloak.agentgatewayClientRoles | default list)) }}{{ fail "derived MCP role must be declared in authKeycloak.agentgatewayClientRoles" }}{{ end -}}
{{- $roles = append $roles $role -}}
{{- end -}}
{{- end -}}
{{- $roles = $roles | uniq | sortAlpha -}}
{{- range concat .Values.authentication.gatewayPermissions .Values.clientApproval.gatewayPermissions -}}
{{- if and (hasPrefix "mcp:" .) (not (has . $roles)) }}{{ fail "explicit MCP scope must match this client's approved bindings" }}{{ end -}}
{{- end -}}
{{- end -}}
{{- $roles | toJson -}}
{{- end -}}
