"""Exercise scoped addon approval and the actual enabled configuration Job."""

import copy
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import jsonschema
import yaml

from helm import ROOT, documents, render, resource


CHART = "keycloak/addon-oidc"
# Synthetic, test-only digest. This is NOT publication evidence or a deployment pin.
TEST_ONLY_UNPUBLISHED_IMAGE = "ghcr.io/neurwerk/k8s-stack-tooling:0.11.1@sha256:" + "0" * 64


def configuration(client="example-addon"):
    return {
        "enabled": True,
        "authentication": {
            "clientId": client,
            "redirectUris": [f"https://{client}.example.com/callback"],
            "webOrigins": [f"https://{client}.example.com"],
            "realmRoles": [f"{client}-user"],
        },
        "clientApproval": {
            "clientId": client, "realmRoles": [f"{client}-user"],
            "redirectUris": [f"https://{client}.example.com/callback"],
            "webOrigins": [f"https://{client}.example.com"],
        },
    }


class AddonOidcTests(unittest.TestCase):
    def test_capture_reader_package_has_only_an_approved_native_login(self):
        release = ROOT / "releases/keycloak/request-capture-reader/reader.yaml"
        values = yaml.safe_load(release.read_text())["spec"]["values"]
        approval = {
            "clientId": "request-capture-reader", "clientType": "public",
            "redirectUris": ["http://127.0.0.1/callback"],
        }
        values.update(enabled=True, clientApproval=approval,
                      authKeycloak={"realm": "example", "adminUser": "setup-admin"})
        def reader(check=True):
            return render(CHART, values, namespace="auth-keycloak", value_files=(), check=check)

        container = resource(reader(), "Job")["spec"]["template"]["spec"]["containers"][0]
        env = {e["name"]: e.get("value") for e in container["env"]}
        self.assertEqual(env["KC_CLIENT_TYPE"], "public")
        self.assertEqual(json.loads(env["KC_REDIRECT_URIS"]), approval["redirectUris"])
        self.assertNotIn("KC_CLIENT_SECRET", env)
        for field in ("KC_REALM_ROLE_SCOPE", "KC_CLIENT_AUDIENCES", "KC_GATEWAY_ROLE_SCOPE", "KC_WEB_ORIGINS"):
            self.assertEqual(json.loads(env[field]), [])
        published_image = values["k8sTools"]["image"]
        values["k8sTools"]["image"] = TEST_ONLY_UNPUBLISHED_IMAGE.replace("0.11.1", "0.24.0")
        self.assertIn("role-free capture reader requires tooling", reader(check=False).stderr)
        values["k8sTools"]["image"] = published_image
        values["authentication"]["realmRoles"] = approval["realmRoles"] = ["studio-user"]
        self.assertIn("must not configure realmRoles", reader(check=False).stderr)
        del values["authentication"]["realmRoles"], approval["realmRoles"]
        values["authentication"]["clientId"] = approval["clientId"] = "other-addon"
        self.assertIn("requires redirectUris, webOrigins and realmRoles", reader(check=False).stderr)

    def test_native_callback_schema_requires_explicit_public_redirect(self):
        chart = ROOT / "charts" / CHART
        validator = jsonschema.Draft7Validator(json.loads((chart / "values.schema.json").read_text()))
        defaults = yaml.safe_load((chart / "values.yaml").read_text())
        callback = "http://127.0.0.1/callback"
        for section in ("authentication", "clientApproval"):
            values = copy.deepcopy(defaults)
            client = values[section]
            client["redirectUris"] = [callback]
            self.assertFalse(validator.is_valid(values))
            del client["clientType"]
            self.assertFalse(validator.is_valid(values))
            client["clientType"] = "public"
            self.assertTrue(validator.is_valid(values))
            for field, url in (
                ("webOrigins", "http://127.0.0.1"), ("postLogoutRedirectUris", callback),
                ("redirectUris", "http://localhost/callback"),
                ("redirectUris", "http://127.0.0.1:8080/callback"),
                ("redirectUris", callback + "/"),
            ):
                with self.subTest(section=section, field=field, url=url):
                    self.assertFalse(validator.is_valid({**values, section: {**client, field: [url]}}))

    def test_native_callback_job_requires_approval_and_capable_tooling(self):
        values = configuration()
        callback = "http://127.0.0.1/callback"
        for section in ("authentication", "clientApproval"):
            values[section].update(clientType="public", redirectUris=[callback])
        values["authKeycloak"] = {"realm": "example", "adminUser": "setup-admin"}
        def render_version(version, check=True):
            values["k8sTools"] = {"image": TEST_ONLY_UNPUBLISHED_IMAGE.replace("0.11.1", version)}
            return render(CHART, values, namespace="auth-keycloak", value_files=(), check=check)

        self.assertIn("mandatory PKCE S256", render_version("0.19.9", check=False).stderr)
        self.assertIn("native loopback redirects require tooling", render_version("0.22.2", check=False).stderr)
        job = resource(render_version("0.22.3"), "Job")
        env = {e["name"]: e.get("value") for e in job["spec"]["template"]["spec"]["containers"][0]["env"]}
        for field in ("KC_REDIRECT_URIS", "KC_APPROVED_REDIRECT_URIS"):
            self.assertEqual(json.loads(env[field]), [callback])
        values["clientApproval"]["redirectUris"] = ["https://example.com/callback"]
        self.assertIn("require exact client approval", render_version("0.22.3", check=False).stderr)

    def derived_configuration(self):
        values = configuration()
        values.update(
            authKeycloak={
                "realm": "example", "adminUser": "setup-admin",
                "agentgatewayClientRoles": ["mcp:alpha:invoke", "mcp:beta:invoke"],
            },
            clientSecret={"name": "example-oidc"},
            aiGateway={"approvedOidcClients": [
                {"clientId": "other-addon", "bindings": ["mcp-beta"]},
                {"clientId": "example-addon", "bindings": ["model-api", "mcp-alpha"]},
            ]},
        )
        values["authentication"].update(
            mode="login+gateway", userTokenForwarding=True, audiences=["agentgateway"],
            gatewayPermissions=["llm:invoke", "model:vendor/Model-1.2:invoke"],
        )
        values["clientApproval"].update(
            mcpScopeFromApprovedBindings=True, audiences=["agentgateway"],
            gatewayPermissions=list(values["authentication"]["gatewayPermissions"]),
        )
        return values

    def gateway_scopes(self, values):
        job = resource(render(CHART, values, namespace="auth-keycloak", value_files=()), "Job")
        container = job["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(container["command"], ["upsert-scoped-oidc-client"])
        env = {entry["name"]: entry.get("value") for entry in container["env"]}
        return [json.loads(env[name]) for name in (
            "KC_GATEWAY_ROLE_SCOPE", "KC_APPROVED_GATEWAY_ROLE_SCOPE"
        )]

    def test_derived_mcp_scope_tracks_only_exact_client_bindings(self):
        values = self.derived_configuration()
        explicit = list(values["authentication"]["gatewayPermissions"])
        self.assertEqual(self.gateway_scopes(values), [explicit + ["mcp:alpha:invoke"]] * 2)
        bindings = values["aiGateway"]["approvedOidcClients"][1]["bindings"]
        bindings.extend(["mcp-beta", "mcp-alpha"])
        values["authentication"]["gatewayPermissions"].append("mcp:alpha:invoke")
        values["clientApproval"]["gatewayPermissions"].append("mcp:alpha:invoke")
        self.assertEqual(
            self.gateway_scopes(values), [explicit + ["mcp:alpha:invoke", "mcp:beta:invoke"]] * 2
        )
        bindings.remove("mcp-beta")
        self.assertEqual(self.gateway_scopes(values), [explicit + ["mcp:alpha:invoke"]] * 2)
        for field in ("authentication", "clientApproval"):
            invalid = copy.deepcopy(values)
            invalid[field]["gatewayPermissions"].append("mcp:beta:invoke")
            result = render(CHART, invalid, namespace="auth-keycloak", value_files=(), check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("this client's approved bindings", result.stderr)

    def test_derived_mcp_scope_rejects_missing_ambiguous_and_undeclared_approval(self):
        values = self.derived_configuration()
        cases = []
        missing = copy.deepcopy(values)
        missing["aiGateway"]["approvedOidcClients"].pop()
        cases.append(missing)
        duplicate = copy.deepcopy(values)
        duplicate["aiGateway"]["approvedOidcClients"].append(
            duplicate["aiGateway"]["approvedOidcClients"][1]
        )
        cases.append(duplicate)
        for binding in ("mcp-", "mcp-Bad", "mcp-bad:invoke", "mcp-undeclared", 42):
            invalid = copy.deepcopy(values)
            invalid["aiGateway"]["approvedOidcClients"][1]["bindings"] = [binding]
            cases.append(invalid)
        login = copy.deepcopy(values)
        login["authentication"]["mode"] = "login-only"
        cases.append(login)
        for invalid in cases:
            with self.subTest(values=invalid):
                result = render(CHART, invalid, namespace="auth-keycloak", value_files=(), check=False)
                self.assertNotEqual(result.returncode, 0)

    def test_disabled_derivation_preserves_existing_job(self):
        values = self.derived_configuration()
        del values["clientApproval"]["mcpScopeFromApprovedBindings"]
        baseline = render(CHART, values, namespace="auth-keycloak", value_files=()).stdout
        values["clientApproval"]["mcpScopeFromApprovedBindings"] = False
        values["aiGateway"] = {"approvedOidcClients": "ignored when disabled"}
        self.assertEqual(
            render(CHART, values, namespace="auth-keycloak", value_files=()).stdout, baseline
        )

    def test_platform_clients_are_reserved_but_application_clients_are_allowed(self):
        for client in (
            "agentgateway",
            "studio",
            "keycloak-api-key-bridge",
            "account",
            "account-console",
            "admin-cli",
            "broker",
            "realm-management",
            "security-admin-console",
        ):
            with self.subTest(client=client):
                result = self.scope(configuration(client), check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("reserved authentication client ID", result.stderr)
        values = configuration("custom-studio")
        values["authKeycloak"] = {"studioClientId": "custom-studio"}
        self.assertIn("reserved authentication client ID", self.scope(values, check=False).stderr)
        for client in ("sample", "second-app", "example-addon"):
            with self.subTest(client=client):
                self.scope(configuration(client))

    def test_enabled_job_wires_approved_scopes_and_local_credentials(self):
        for gateway in (False, True):
            with self.subTest(gateway=gateway):
                values = configuration()
                values.update(
                    k8sTools={"image": TEST_ONLY_UNPUBLISHED_IMAGE},
                    authKeycloak={"realm": "example", "adminUser": "setup-admin"},
                    clientSecret={"name": "example-oidc", "key": "clientSecret"},
                )
                auth = values["authentication"]
                auth.update(roleClaim="example_roles", refreshTokenRotation=not gateway)
                if gateway:
                    auth.update(
                        mode="login+gateway",
                        userTokenForwarding=True,
                        audiences=["agentgateway"],
                        gatewayPermissions=["llm:invoke", "model:vendor/Model-1.2:invoke"],
                    )
                    values["clientApproval"].update(
                        audiences=["agentgateway"], gatewayPermissions=auth["gatewayPermissions"]
                    )
                result = render(CHART, values, namespace="auth-keycloak", value_files=())
                schema = subprocess.run(
                    ["kubeconform", "-strict", "-summary"],
                    input=result.stdout, capture_output=True, text=True, check=False,
                )
                self.assertEqual(schema.returncode, 0, schema.stdout + schema.stderr)
                with tempfile.TemporaryDirectory() as directory:
                    manifest = Path(directory) / "test-only-render.yaml"
                    manifest.write_text(result.stdout)
                    lint = subprocess.run(
                        ["kube-linter", "lint", "--config", str(ROOT / ".kube-linter.yaml"), str(manifest)],
                        capture_output=True, text=True, check=False,
                    )
                self.assertEqual(lint.returncode, 0, lint.stdout + lint.stderr)
                self.assertEqual({d["kind"] for d in documents(result)}, {"Job", "NetworkPolicy"})
                self.assertTrue(
                    all(d["metadata"]["namespace"] == "auth-keycloak" for d in documents(result))
                )
                job = resource(result, "Job")
                template = job["spec"]["template"]
                self.assertEqual(
                    template["metadata"]["labels"]["app.kubernetes.io/component"], "configuration"
                )
                pod = template["spec"]
                self.assertFalse(pod["automountServiceAccountToken"])
                self.assertEqual(
                    pod["securityContext"],
                    {
                        "runAsNonRoot": True,
                        "runAsUser": 1000,
                        "runAsGroup": 1000,
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                )
                self.assertEqual(len(pod["containers"]), 1)
                container = pod["containers"][0]
                self.assertEqual(container["image"], TEST_ONLY_UNPUBLISHED_IMAGE)
                self.assertEqual(container["command"], ["upsert-scoped-oidc-client"])
                self.assertEqual(
                    container["securityContext"],
                    {
                        "allowPrivilegeEscalation": False,
                        "readOnlyRootFilesystem": True,
                        "capabilities": {"drop": ["ALL"]},
                    },
                )
                env = {e["name"]: e for e in container["env"]}
                self.assertNotIn("KC_POST_LOGOUT_REDIRECT_URIS", env)
                self.assertNotIn("KC_APPROVED_POST_LOGOUT_REDIRECT_URIS", env)
                for name, expected in {
                    "KC_CLIENT_ID": "example-addon",
                    "KC_REALM": "example",
                    "KC_ADMIN_USER": "setup-admin",
                    "KC_ROLE_CLAIM": "example_roles",
                    "KC_INTERNAL_URL": "http://auth-keycloak-keycloak-service.auth-keycloak.svc.cluster.local",
                    "KC_REFRESH_TOKEN_ROTATION_ENABLED": "false" if gateway else "true",
                }.items():
                    self.assertEqual(env[name]["value"], expected)
                for name, expected in {
                    "KC_REDIRECT_URIS": auth["redirectUris"],
                    "KC_WEB_ORIGINS": auth["webOrigins"],
                    "KC_REALM_ROLE_SCOPE": auth["realmRoles"],
                    "KC_CLIENT_AUDIENCES": ["agentgateway"] if gateway else [],
                    "KC_GATEWAY_ROLE_SCOPE": auth.get("gatewayPermissions", []),
                    "KC_APPROVED_GATEWAY_ROLE_SCOPE": auth.get("gatewayPermissions", []),
                    "KC_APPROVED_REDIRECT_URIS": auth["redirectUris"],
                    "KC_APPROVED_WEB_ORIGINS": auth["webOrigins"],
                }.items():
                    self.assertEqual(json.loads(env[name]["value"]), expected)
                secrets = {
                    name: entry["valueFrom"] for name, entry in env.items() if "valueFrom" in entry
                }
                self.assertEqual(
                    secrets,
                    {
                        "KC_ADMIN_PASSWORD": {
                            "secretKeyRef": {"name": "auth-keycloak-secret", "key": "adminPassword"}
                        },
                        "KC_CLIENT_SECRET": {
                            "secretKeyRef": {"name": "example-oidc", "key": "clientSecret"}
                        },
                    },
                )
                policy = resource(result, "NetworkPolicy")["spec"]
                self.assertEqual(policy["policyTypes"], ["Ingress", "Egress"])
                self.assertEqual(policy["ingress"], [])
                for key, value in policy["podSelector"]["matchLabels"].items():
                    self.assertEqual(template["metadata"]["labels"][key], value)
                self.assertEqual(
                    policy["egress"],
                    [
                        {
                            "to": [
                                {
                                    "namespaceSelector": {
                                        "matchLabels": {
                                            "kubernetes.io/metadata.name": "kube-system"
                                        }
                                    },
                                    "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
                                }
                            ],
                            "ports": [
                                {"protocol": "UDP", "port": 53},
                                {"protocol": "TCP", "port": 53},
                            ],
                        },
                        {
                            "to": [
                                {
                                    "podSelector": {
                                        "matchLabels": {"app": "auth-keycloak-keycloak-app"}
                                    }
                                }
                            ],
                            "ports": [{"protocol": "TCP", "port": 8080}],
                        },
                    ],
                )

    def test_explicit_logout_requires_approval_and_capable_runtime(self):
        values = configuration()
        requested = ["https://example-addon.example.com/auth"]
        approved = requested + ["https://example-addon.example.com/signed-out"]
        values["authentication"]["postLogoutRedirectUris"] = requested
        values["clientApproval"]["postLogoutRedirectUris"] = approved
        values.update(
            authKeycloak={"realm": "example", "adminUser": "setup-admin"},
            clientSecret={"name": "example-oidc"},
            k8sTools={"image": TEST_ONLY_UNPUBLISHED_IMAGE},
        )
        result = render(CHART, values, namespace="auth-keycloak", value_files=(), check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("explicit postLogoutRedirectUris require tooling >=0.13.6", result.stderr)
        # Synthetic test-only digest, not a deployment pin or publication evidence.
        values["k8sTools"] = {
            "image": "ghcr.io/neurwerk/k8s-stack-tooling:0.13.6@sha256:" + "0" * 64
        }
        result = render(CHART, values, namespace="auth-keycloak", value_files=())
        env = {
            e["name"]: e.get("value")
            for e in resource(result, "Job")["spec"]["template"]["spec"]["containers"][0]["env"]
        }
        self.assertEqual(json.loads(env["KC_POST_LOGOUT_REDIRECT_URIS"]), requested)
        self.assertEqual(json.loads(env["KC_APPROVED_POST_LOGOUT_REDIRECT_URIS"]), approved)
        legacy = copy.deepcopy(values)
        del legacy["authentication"]["postLogoutRedirectUris"]
        result = render(CHART, legacy, namespace="auth-keycloak", value_files=())
        env_names = {
            e["name"]
            for e in resource(result, "Job")["spec"]["template"]["spec"]["containers"][0]["env"]
        }
        self.assertNotIn("KC_POST_LOGOUT_REDIRECT_URIS", env_names)
        self.assertNotIn("KC_APPROVED_POST_LOGOUT_REDIRECT_URIS", env_names)
        for approval in (None, ["https://example-addon.example.com/auth/"], approved[1:]):
            with self.subTest(approval=approval):
                invalid = copy.deepcopy(values)
                if approval is None:
                    del invalid["clientApproval"]["postLogoutRedirectUris"]
                else:
                    invalid["clientApproval"]["postLogoutRedirectUris"] = approval
                result = render(
                    CHART, invalid, namespace="auth-keycloak", value_files=(), check=False
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("postLogoutRedirectUris require exact client approval", result.stderr)

    def test_logout_lists_reject_empty_duplicate_and_unsafe_urls(self):
        for uris in (
            [], [""], ["https://example.com/auth"] * 2,
            ["http://example.com/auth"], ["https://example.com/*"],
            ["https://example.com/auth#fragment"], ["https://user@example.com/auth"],
            ["https://example.com/auth with space"], ["https://example.com/\\auth"],
        ):
            for field in ("authentication", "clientApproval"):
                with self.subTest(field=field, uris=uris):
                    values = configuration()
                    values[field]["postLogoutRedirectUris"] = uris
                    self.assertNotEqual(self.scope(values, check=False).returncode, 0)

    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.scope_chart = Path(cls.directory.name)
        (cls.scope_chart / "templates").mkdir()
        source = ROOT / "charts" / CHART
        for filename in (
            "Chart.yaml",
            "values.yaml",
            "values.schema.json",
            "templates/_helpers.tpl",
        ):
            shutil.copyfile(source / filename, cls.scope_chart / filename)
        # Invoke the production approval functions, independently of the publication gate.
        (cls.scope_chart / "templates/scope.yaml").write_text(
            '{{ include "addon-oidc.validateAccess" . }}\n'
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: scope\ndata:\n"
            '  gateway: {{ include "addon-oidc.gatewayScope" . | quote }}\n'
        )

    def scope(self, values, **kwargs):
        return render(self.scope_chart, values, namespace="auth-keycloak", value_files=(), **kwargs)

    def test_disabled_chart_and_missing_or_old_runtime_cannot_create_jobs(self):
        self.assertEqual(documents(render(CHART, value_files=())), [])
        values = configuration()
        values["k8sTools"] = {"image": ""}
        result = render(CHART, values, namespace="auth-keycloak", value_files=(), check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("published immutable tooling image", result.stderr)
        # Published historical pin, deliberately below the supported minimum.
        values["k8sTools"] = {
            "image": "ghcr.io/neurwerk/k8s-stack-tooling:0.7.4@sha256:"
            "6f6a72a2b16f6bd93771c60190f5e0dba552790c283ea99ad4005cbf94e6894e"
        }
        result = render(CHART, values, namespace="auth-keycloak", value_files=(), check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("tooling >=0.11.1", result.stderr)

    def test_login_and_two_gateway_addons_require_only_configuration(self):
        for client in ("example-addon", "second-addon"):
            with self.subTest(client=client):
                values = configuration(client)
                self.assertEqual(
                    json.loads(resource(self.scope(values), "ConfigMap")["data"]["gateway"]), []
                )
                request = values["authentication"]
                request.update(
                    mode="login+gateway",
                    userTokenForwarding=True,
                    audiences=["agentgateway"],
                    gatewayPermissions=["llm:invoke", "model:vendor/Model-1.2:invoke"],
                )
                values["clientApproval"]["audiences"] = ["agentgateway"]
                for approved in ([], ["llm:invoke", "model:other:invoke"]):
                    values["clientApproval"]["gatewayPermissions"] = approved
                    self.assertNotEqual(self.scope(values, check=False).returncode, 0)
                values["clientApproval"]["gatewayPermissions"] = request["gatewayPermissions"]
                self.assertEqual(
                    json.loads(resource(self.scope(values), "ConfigMap")["data"]["gateway"]),
                    request["gatewayPermissions"],
                )

    def test_unapproved_or_unsafe_configuration_is_rejected(self):
        changes = [
            ("clientApproval", {"clientId": "other"}),
            ("clientApproval", {"realmRoles": []}),
            ("clientApproval", {"redirectUris": ["https://other.example.com/callback"]}),
            ("clientApproval", {"webOrigins": ["https://other.example.com"]}),
            ("authentication", {"audiences": ["other-api"]}),
            ("authentication", {"mode": "login+gateway", "audiences": ["agentgateway"]}),
            ("authentication", {"gatewayPermissions": ["llm:invoke"]}),
            ("authentication", {"roleClaim": "sub"}),
            ("authentication", {"redirectUris": ["https://example.com/*"]}),
            ("authentication", {"webOrigins": ["https://example.com/"]}),
        ]
        for field, change in changes:
            with self.subTest(field=field, change=change):
                values = copy.deepcopy(configuration())
                values[field].update(change)
                self.assertNotEqual(self.scope(values, check=False).returncode, 0)
        result = render(
            self.scope_chart, configuration(), namespace="application", value_files=(), check=False
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must run in auth-keycloak", result.stderr)
