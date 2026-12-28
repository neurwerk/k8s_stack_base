"""Opt-in v5 routing, identity isolation and effective catalog contracts."""

import copy
import json
import re
import unittest

import yaml
from celpy import CELEvalError, Environment, celtypes, json_to_cel

from helm import documents, render, resource


PROVIDER_GROUPS = ("self-hosted-api-providers", "external-api-providers", "external-subscription-providers")


def configured_providers(values):
    return [entry for group in PROVIDER_GROUPS for entry in values.get(group, [])]


def catalog_owners(catalog):
    return [entry for group in (*PROVIDER_GROUPS, "mcp-servers") for entry in catalog[group]]


def binding_values():
    return {
        "guardrails": {"llmPolicyEngine": {"models": []}},
        "authKeycloak": {
            "agentgatewayClientRoles": [
                "llm:invoke",
                "model:remote/example/model:invoke",
                "model:example-chat:invoke",
                "model:example-claude:invoke",
                "model:example-gemini:invoke",
                "model:example-router:invoke",
                "model:local-chat:invoke",
                "provider:openai:global-use",
                "provider:anthropic:global-use",
                "provider:google:global-use",
                "provider:openrouter:global-use",
            ]
        },
        "infraAgentgatewayWrapperSecrets": {"providerCredentials": {
            name: "synthetic-credential" for name in ["example-openai-key", "example-anthropic-key", "example-google-key", "example-openrouter-key"]
        }},
        "external-api-providers": [
                {
                    "id": "openai",
                    "enabled": True,
                    "providerId": "openai",
                    "upstreamURL": "https://provider.example.test/v1",
                    "credentialSources": ["override", "global"],
                    "authSecret": "example-openai-key",
                    "routes": {"api": {"enabled": True}, "inspected": {"enabled": True}},
                    "profiles": ["openai-chat-completions-v1", "openai-responses-v1"],
                    "models": [{"name": "example-chat", "upstreamModel": "provider-chat"}],
                },
                {
                    "id": "anthropic",
                    "enabled": True,
                    "providerId": "anthropic",
                    "provider": "Anthropic",
                    "upstreamURL": "https://anthropic.example.test/v1",
                    "credentialSources": ["override", "global"],
                    "authSecret": "example-anthropic-key",
                    "routes": {"api": {"enabled": True}, "inspected": {"enabled": True}},
                    "profiles": ["anthropic-messages-v1"],
                    "models": [{"name": "example-claude", "upstreamModel": "provider-claude"}],
                },
                {
                    "id": "google",
                    "enabled": True,
                    "providerId": "google",
                    "provider": "Gemini",
                    "upstreamURL": "https://google.example.test",
                    "credentialSources": ["override", "global"],
                    "authSecret": "example-google-key",
                    "routes": {"api": {"enabled": False}, "inspected": {"enabled": True}},
                    "profiles": ["google-generate-content-v1"],
                    "models": [{"name": "example-gemini", "upstreamModel": "provider-gemini"}],
                },
                {
                    "id": "openrouter",
                    "enabled": True,
                    "providerId": "openrouter",
                    "provider": "Openrouter",
                    "upstreamURL": "https://router.example.test/api/v1",
                    "credentialSources": ["override", "global"],
                    "authSecret": "example-openrouter-key",
                    "routes": {"api": {"enabled": True}, "inspected": {"enabled": True}},
                    "profiles": ["openai-chat-completions-v1", "openai-responses-v1"],
                    "models": [{"name": "example-router", "upstreamModel": "provider/router-chat"}],
                },
        ],
        "self-hosted-api-providers": [{
            "id": "local", "enabled": True,
            "upstreamURL": "http://local-model.example.svc.cluster.local:8080/v1",
            "credentialSources": ["none"],
            "routes": {"api": {"enabled": True}, "inspected": {"enabled": False}},
            "profiles": ["openai-chat-completions-v1"],
            "models": [{"name": "local-chat", "upstreamModel": "local-provider-chat"}],
        }],
        "aiGateway": {
            "enabled": True,
            "proxy": {
                "enabled": True,
                "hostname": "proxy.example.test",
                "tlsSecretName": "example-proxy-tls",
                "signerSecretName": "example-inspection-signer",
                "ingressPeers": [
                    {
                        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                        "podSelector": {"matchLabels": {"app.kubernetes.io/name": "traefik"}},
                    }
                ],
            },
        },
    }


class ApprovedOidcTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        values = binding_values()
        values["mcp-servers"] = {"enabled": True, "studioSetup": {"enabled": True}, "contextforgeRoutesEnabled": ["context7"],
                         "catalog": {"presets": {"context7": {"enabled": True}}}}
        values["authKeycloak"]["agentgatewayClientRoles"].append("mcp:context7:invoke")
        values["aiGateway"]["approvedOidcClients"] = [
            {"clientId": "addon-one", "bindings": ["openai", "mcp-context7"]},
            {"clientId": "addon-two", "bindings": ["local"]},
        ]
        cls.values = values
        cls.rendered = render("agentgateway", values)
        traffic = resource(cls.rendered, "AgentgatewayPolicy", "ai-admission-api-bindings")["spec"]["traffic"]
        cls.expression = traffic["authorization"]["policy"]["matchExpressions"][0]
        cls.roles = ["llm:invoke", "model:example-chat:invoke", "model:local-chat:invoke",
                     "provider:openai:global-use", "mcp:context7:invoke"]

    def evaluate(self, expression, context):
        env = Environment()
        # AgentGateway's raw() preserves repeated header values; model that
        # extension while evaluating the actual rendered CEL without rewriting it.
        program = env.program(env.compile(expression), functions={
            "raw": lambda headers: celtypes.MapType({
                key: celtypes.ListType([value]) for key, value in headers.items()
            }),
        })
        try:
            return bool(program.evaluate({key: json_to_cel(value) for key, value in context.items()}))
        except CELEvalError:
            return False

    def admitted(self, client="addon-one", path="/bindings/openai/v1/chat/completions",
                 audience="agentgateway", roles=None, method="POST", **claims):
        jwt = {"sub": "test-user", "typ": "Bearer", "azp": client, "aud": audience,
               "resource_access": {"agentgateway": {"roles": self.roles if roles is None else roles}}}
        jwt.update(claims)
        context = {
            "jwt": jwt, "extauthz": {},
            "request": {"path": path, "method": method, "headers": {
                "authorization": "Bearer synthetic",
                **({} if path.startswith("/mcp/") else {
                    "x-neurwerk-credential-mode": "none" if path.startswith("/bindings/local/") else "global"}),
            }},
        }
        if not self.evaluate(self.expression, context):
            return False
        policies = {
            "/bindings/openai/": "ai-openai-api-processing",
            "/bindings/local/": "ai-local-api-processing",
            "/mcp/": "mcp-context7-policy",
        }
        name = next((name for prefix, name in policies.items() if path.startswith(prefix)), None)
        if name is None:
            return False
        traffic = resource(self.rendered, "AgentgatewayPolicy", name)["spec"]["traffic"]
        expression = traffic["authorization"]["policy"]["matchExpressions"][0]
        context["metadata"] = {"neurwerk_identity": {
            "contract_version": 1, "entry_mode": "api", "principal_id": jwt["sub"],
            "permissions": jwt["resource_access"]["agentgateway"]["roles"],
            "policy_revision": re.search(r'policy_revision == "([a-f0-9]+)"', expression).group(1),
            "path": path, "method": method, "standard_oidc": True, "provider_headers": [],
            "provider_credential_source": "none" if path.startswith(("/bindings/local/", "/mcp/")) else "global",
        }}
        return self.evaluate(expression, context)

    def test_two_addons_are_scoped_to_exact_bindings(self):
        self.assertTrue(self.admitted())
        self.assertTrue(self.admitted(audience=["other", "agentgateway"]))
        self.assertTrue(self.admitted(client="addon-two", path="/bindings/local/v1/chat/completions"))
        for method in ["POST", "GET", "DELETE"]:
            self.assertTrue(self.admitted(path="/mcp/context7", method=method))
        for client, path in [
            ("addon-one", "/bindings/local/v1/chat/completions"),
            ("addon-two", "/bindings/openai/v1/chat/completions"),
            ("addon-two", "/mcp/context7"),
            ("addon-one", "/bindings/mcp-context7/mcp"),
            ("addon-one", "/mcp/context7/"),
            ("addon-one", "/mcp/context7/extra"),
            ("addon-one", "/mcp/unknown"),
            ("addon-one", "/bindings/openai/v1/chat/completions/extra"),
            ("addon-one", "/v1/chat/completions"),
        ]:
            with self.subTest(client=client, path=path):
                self.assertFalse(self.admitted(client=client, path=path))

        values = copy.deepcopy(self.values)
        values["aiGateway"]["selfHosted"] = {
            "enabled": True, "chatBindingId": "local",
            "transcription": {"enabled": True, "upstreamURL": "https://whisper.example.test",
                              "upstreamModel": "runtime/whisper"},
        }
        values["aiGateway"]["approvedOidcClients"].append(
            {"clientId": "addon-speech", "bindings": ["self-hosted"]})
        whisper_grant = "model:self-hosted/stt-general:invoke"
        values["authKeycloak"]["agentgatewayClientRoles"].append(whisper_grant)
        rendered = render("agentgateway", values)
        for policy, path, method, client, grants, expected in [
            ("local", "/bindings/local/v1/chat/completions", "POST", "addon-two", self.roles, False),
            ("local", "/self-hosted/api/v1/chat/completions", "POST", "addon-two", self.roles, True),
            ("local", "/self-hosted/api/v1/chat/completions", "POST", "addon-speech", self.roles, False),
            ("native-whisper", "/self-hosted/api/v1/audio/transcriptions", "POST", "addon-two", [*self.roles, whisper_grant], False),
            ("native-whisper", "/self-hosted/api/v1/audio/transcriptions", "POST", "addon-speech", self.roles, False),
            ("native-whisper", "/self-hosted/api/v1/audio/transcriptions", "POST", "addon-speech", [*self.roles, whisper_grant], True),
            ("native-whisper", "/self-hosted/api/v1/audio/transcriptions", "GET", "addon-speech", [*self.roles, whisper_grant], False),
        ]:
            with self.subTest(policy=policy, path=path, method=method, client=client, grants=grants):
                name = "ai-local-api-processing" if policy == "local" else "ai-native-whisper-processing"
                traffic = resource(rendered, "AgentgatewayPolicy", name)["spec"]["traffic"]
                expression = traffic["authorization"]["policy"]["matchExpressions"][0]
                identity = {
                    "contract_version": 1, "entry_mode": "api", "principal_id": "test-user",
                    "permissions": grants, "policy_revision": re.search(
                        r'policy_revision == "([a-f0-9]+)"', expression).group(1),
                    "path": path, "method": method, "provider_headers": [],
                    "provider_credential_source": "none",
                }
                context = {"jwt": {"sub": "test-user", "azp": client, "aud": "agentgateway"},
                           "metadata": {"neurwerk_identity": identity}}
                self.assertEqual(self.evaluate(expression, context), expected)

    def test_client_audience_and_permissions_fail_closed(self):
        for claims in [{"client": "unapproved"}, {"client": ""}, {"azp": None},
                       {"audience": "addon-browser"}, {"audience": ["addon-browser"]},
                       {"audience": None}, {"audience": 7}, {"sub": ""},
                       {"roles": []}, {"roles": "llm:invoke"},
                       {"roles": [r for r in self.roles if r != "llm:invoke"]},
                       {"roles": [r for r in self.roles if r != "provider:openai:global-use"]},
                        {"resource_access": {}}, {"typ": "ID"}, {"typ": None},
                       {"path": "/mcp/context7", "roles": ["llm:invoke"]}]:
            with self.subTest(claims=claims):
                self.assertFalse(self.admitted(**claims))

    def test_builtin_and_managed_key_access_remains_independent(self):
        self.assertTrue(self.admitted(client="agentgateway"))
        self.assertFalse(self.admitted(client="addon-browser"))
        self.assertTrue(self.admitted(client="studio", path="/mcp/context7",
                                      realm_access={"roles": ["studio-user"]}))
        self.assertFalse(self.admitted(client="studio", realm_access={"roles": ["studio-user"]}))
        self.assertFalse(self.admitted(client="studio", path="/mcp/context7"))
        self.assertTrue(self.evaluate(self.expression, {
            "jwt": {}, "extauthz": {"contract_version": 1, "principal_id": "service-user",
                "credential_id": "key-id", "credential_kind": "managed", "permissions": self.roles},
            "request": {"path": "/bindings/openai/v1/chat/completions", "method": "POST",
                        "headers": {"x-neurwerk-authorization": "Bearer synthetic"}},
        }))

    def test_invalid_approvals_are_rejected_at_render(self):
        for approval in [
            {"clientId": "studio", "bindings": ["openai"]},
            {"clientId": "agentgateway", "bindings": ["openai"]},
            {"clientId": "addon-one", "bindings": ["unknown"]},
            {"clientId": "addon-one", "bindings": ["google"]},
            {"clientId": "addon-one", "bindings": ["mcp-unknown"]},
            {"clientId": "addon-one", "bindings": []},
            {"clientId": "addon-one", "bindings": ["openai"], "permissions": ["llm:invoke"]},
        ]:
            with self.subTest(approval=approval):
                values = binding_values()
                values["aiGateway"]["approvedOidcClients"] = [approval]
                self.assertNotEqual(render("agentgateway", values, check=False).returncode, 0)

    def test_addon_access_requires_explicit_binding_approval(self):
        for mode in ["omitted", "null", "narrow", "revoked"]:
            with self.subTest(mode=mode):
                values = binding_values()
                values["mcp-servers"] = self.values["mcp-servers"]
                values["authKeycloak"]["agentgatewayClientRoles"].append("mcp:context7:invoke")
                if mode == "null":
                    values["aiGateway"]["approvedOidcClients"] = None
                elif mode == "narrow":
                    values["aiGateway"]["approvedOidcClients"] = [
                        {"clientId": "addon-browser", "bindings": ["openai"]},
                    ]
                elif mode == "revoked":
                    values["aiGateway"]["approvedOidcClients"] = []
                rendered = render("agentgateway", values)
                self.rendered = rendered
                traffic = resource(rendered, "AgentgatewayPolicy", "ai-admission-api-bindings")["spec"]["traffic"]
                self.expression = traffic["authorization"]["policy"]["matchExpressions"][0]
                for audience in ["agentgateway", ["agentgateway"], "addon-browser", ["addon-browser"]]:
                    self.assertEqual(self.admitted(client="addon-browser", audience=audience),
                                     mode == "narrow" and "agentgateway" in audience)
                for path in ["/bindings/local/v1/chat/completions", "/mcp/context7"]:
                    self.assertFalse(self.admitted(client="addon-browser", path=path))
                self.assertFalse(self.admitted(client="addon-browser", path="/v1/chat/completions"))
                self.assertFalse(self.admitted(client="addon-browser", path="/bindings/openai/v1/chat/completions/extra"))
                self.assertFalse(self.admitted(client="addon-one"))
                self.assertTrue(self.admitted(client="agentgateway"))
                self.assertTrue(self.admitted(client="studio", path="/mcp/context7",
                                              realm_access={"roles": ["studio-user"]}))
                self.assertFalse(self.admitted(client="studio", path="/mcp/context7"))
                self.assertFalse(self.admitted(client="studio", realm_access={"roles": ["studio-user"]}))

    def test_approval_does_not_replace_destination_permissions(self):
        model = next(doc for doc in documents(self.rendered)
                     if doc["kind"] == "AgentgatewayModel"
                     and doc["spec"].get("policies", {}).get("auth", {}).get("secretRef", {}).get("name") == "example-openai-key")
        expression = model["spec"]["policies"]["authorization"]["policy"]["matchExpressions"][0]
        revision = re.search(r'policy_revision == "([a-f0-9]+)"', expression).group(1)
        for roles, expected in [(self.roles, True),
                                ([r for r in self.roles if r != "model:example-chat:invoke"], False),
                                ([r for r in self.roles if r != "provider:openai:global-use"], False)]:
            admission = {"binding_id": "openai", "provider_credential_source": "global",
                         "policy_revision": revision, "permissions": roles}
            context = {**admission, "resolved_model": "provider-chat", "destination_id": "example-chat",
                       "dispatch_destination_id": "example-chat", "dispatch_binding_id": "openai",
                       "requested_model": "example-chat", "content_tracing_enabled": False,
                       "pii_policy": {"enabled": True}}
            with self.subTest(roles=roles):
                self.assertEqual(self.evaluate(expression, {
                    "metadata": {"neurwerk_admission": admission},
                    "extproc": {"neurwerk.request_context": context},
                }), expected)
        mcp = resource(self.rendered, "AgentgatewayPolicy", "mcp-context7-policy")
        expression = mcp["spec"]["traffic"]["authorization"]["policy"]["matchExpressions"][0]
        for path, roles, expected in [("/mcp/context7", self.roles, True),
                                      ("/mcp/context7", ["llm:invoke"], False),
                                      ("/bindings/mcp-context7/mcp", self.roles, False),
                                      ("/mcp/openai", self.roles, False)]:
            self.assertEqual(self.evaluate(expression, {"jwt": {}, "metadata": {"neurwerk_identity": {
                "contract_version": 1, "policy_revision": revision, "entry_mode": "api",
                "principal_id": "test-user", "permissions": roles, "provider_headers": [],
                "path": path, "method": "POST", "provider_credential_source": "none",
            }}}), expected)


class ModelAttachmentIsolationTests(unittest.TestCase):
    @staticmethod
    def pdf_values():
        values = binding_values()
        binding = values["self-hosted-api-providers"][0]
        model = binding["models"][0]
        model.update(piiMode="disabled", supportsImages=True, attachments={
            "documents": {"mode": "extract-text", "pdf": {"mode": "render-images"}},
            "images": {"mode": "forward-normalized", "policy": "unchecked"},
        })
        binding["models"].append({"name": "local-text", "upstreamModel": "local-text",
                                  "attachments": {"documents": {"mode": "extract-text"}}})
        values["authKeycloak"]["agentgatewayClientRoles"].append("model:local-text:invoke")
        values["docling"] = {"enabled": True, "mode": "internal"}
        return values, binding, model

    def test_pdf_render_override_preserves_default_and_sibling_extraction(self):
        for override_first in (False, True):
            for enabled in (False, True):
                with self.subTest(override_first=override_first, enabled=enabled):
                    values, binding, model = self.pdf_values()
                    if not enabled:
                        del model["attachments"]["documents"]["pdf"]
                    if override_first:
                        binding["models"].reverse()
                    rendered = render("agentgateway", values)
                    traffic = resource(rendered, "AgentgatewayPolicy", "ai-local-api-processing")["spec"]["traffic"]
                    for processor in traffic["extProc"]["conditional"]:
                        expression = processor["policy"]["metadataContext"]["neurwerk.destination_policy"]["destination_policy"]
                        policy = json.loads(expression.split(".merge(", 1)[0])
                        self.assertEqual(policy["document_modes"], {
                            "local-chat": "extract-text", "local-text": "extract-text",
                        })
                        if enabled:
                            self.assertEqual(policy["pdf_modes"], {"local-chat": "render-images"})
                        else:
                            self.assertNotIn("pdf_modes", policy)

    def test_pdf_override_rejects_malformed_and_incompatible_routes(self):
        for pdf in ("render-images", [], {}, {"mode": "unknown"}, {"mode": 1},
                    {"mode": "render-images", "extra": True}):
            with self.subTest(pdf=pdf):
                values, _, model = self.pdf_values()
                model["attachments"]["documents"]["pdf"] = pdf
                failed = render("agentgateway", values, check=False)
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn("attachments.documents.pdf", failed.stderr)
        for change in ("checked", "nonvision", "pii", "blocked", "external"):
            with self.subTest(change=change):
                values, binding, model = self.pdf_values()
                if change == "checked":
                    model["attachments"]["images"]["policy"] = "enforce"
                elif change == "nonvision":
                    model["supportsImages"] = False
                elif change == "pii":
                    model["piiMode"] = "enforce"
                elif change == "blocked":
                    model["attachments"]["documents"]["mode"] = "block"
                else:
                    target = values["external-api-providers"][0]
                    target["models"] = binding["models"]
                    values["self-hosted-api-providers"] = []
                failed = render("agentgateway", values, check=False)
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn("PDF render-images requires", failed.stderr)

    def test_rendered_pdf_limit_is_bounded_and_model_scoped(self):
        for limit in (None, 1, 10, 20):
            with self.subTest(limit=limit):
                values, _, model = self.pdf_values()
                pdf = model["attachments"]["documents"]["pdf"]
                if limit is not None:
                    pdf["maxRenderedPages"] = limit
                rendered = render("agentgateway", values)
                traffic = resource(rendered, "AgentgatewayPolicy", "ai-local-api-processing")["spec"]["traffic"]
                expression = traffic["extProc"]["conditional"][0]["policy"]["metadataContext"]["neurwerk.destination_policy"]["destination_policy"]
                policy = json.loads(expression.split(".merge(", 1)[0])
                self.assertEqual(policy["pdf_modes"], {"local-chat": "render-images"})
                self.assertEqual(set(policy["document_modes"].values()), {"extract-text"})
                if limit is None:
                    self.assertNotIn("pdf_max_rendered_pages", policy)
                else:
                    self.assertEqual(policy["pdf_max_rendered_pages"], {"local-chat": limit})
        for mode, limit in [("render-images", limit) for limit in (0, 21, "10", 1.5, True)] + [
            ("block", 10), ("extract-text", 10),
        ]:
            with self.subTest(mode=mode, limit=limit):
                values, _, model = self.pdf_values()
                model["attachments"]["documents"]["pdf"] = {"mode": mode, "maxRenderedPages": limit}
                failed = render("agentgateway", values, check=False)
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn("maxRenderedPages must be an integer", failed.stderr)

    def test_pdf_extraction_keeps_checked_nonvision_routes(self):
        for enabled in (False, True):
            with self.subTest(docling=enabled):
                values = binding_values()
                model = values["external-api-providers"][0]["models"][0]
                model.update(piiMode="enforce", supportsImages=False, attachments={
                    "documents": {"mode": "block", "pdf": {"mode": "extract-text"}},
                    "images": {"mode": "block"},
                })
                values["docling"] = {"enabled": enabled, "mode": "internal"}
                rendered = render("agentgateway", values, check=False)
                if not enabled:
                    self.assertNotEqual(rendered.returncode, 0)
                    self.assertIn("attachment extraction requires", rendered.stderr)
                    continue
                self.assertEqual(rendered.returncode, 0, rendered.stderr)
                traffic = resource(rendered, "AgentgatewayPolicy", "ai-openai-api-processing")["spec"]["traffic"]
                expression = traffic["extProc"]["conditional"][0]["policy"]["metadataContext"]["neurwerk.destination_policy"]["destination_policy"]
                policy = json.loads(expression.split(".merge(", 1)[0])
                self.assertEqual(policy["pdf_modes"], {"example-chat": "extract-text"})
                self.assertNotIn("pdf_fallbacks", policy)
                self.assertEqual(policy["document_modes"], {"example-chat": "block"})
                self.assertEqual(policy["image_forwarding"], {"example-chat": "none"})
                self.assertNotIn("pdf_max_rendered_pages", policy)

    def test_retired_native_first_and_fallback_are_rejected(self):
        overrides = [
            {"mode": "native-first"},
            *[{"mode": mode, "fallback": value}
              for mode in ("native-first", "block", "extract-text", "render-images")
              for value in (None, "", True, "extract-text", "render-images")],
        ]
        for pdf in overrides:
            with self.subTest(pdf=pdf):
                values, _, model = self.pdf_values()
                model["attachments"]["documents"]["pdf"] = pdf
                failed = render("agentgateway", values, check=False)
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn("attachments.documents.pdf", failed.stderr)

    def test_pdf_extraction_override_requires_extraction_service(self):
        for mode in ("block", "extract-text"):
            for enabled in (False, True):
                with self.subTest(mode=mode, enabled=enabled):
                    values = binding_values()
                    model = values["self-hosted-api-providers"][0]["models"][0]
                    model["attachments"] = {"documents": {"mode": "block", "pdf": {"mode": mode}}}
                    values["docling"] = {"enabled": enabled, "mode": "internal"}
                    rendered = render("agentgateway", values, check=False)
                    if mode == "extract-text" and not enabled:
                        self.assertNotEqual(rendered.returncode, 0)
                        self.assertIn("attachment extraction requires", rendered.stderr)
                    else:
                        self.assertEqual(rendered.returncode, 0, rendered.stderr)

    @staticmethod
    def values():
        values = binding_values()
        binding = next(row for row in values["external-api-providers"] if row["id"] == "openrouter")
        binding["attachments"] = {"images": {"mode": "block"}, "documents": {"mode": "block"}}
        binding["models"] = [
            {"name": "example-router", "upstreamModel": "provider/router-chat"},
            {"name": "image-model", "upstreamModel": "provider/image", "supportsImages": True,
             "attachments": {"images": {"mode": "forward-normalized"}}},
        ]
        values["authKeycloak"]["agentgatewayClientRoles"].append("model:image-model:invoke")
        values["docling"] = {"enabled": True, "mode": "internal"}
        return values, binding

    def test_model_overrides_preserve_sibling_policies_in_both_orders(self):
        for override_first in (False, True):
            with self.subTest(override_first=override_first):
                values, binding = self.values()
                if override_first:
                    binding["models"].reverse()
                rendered = render("agentgateway", values)
                for entry in ("api", "proxy"):
                    traffic = resource(rendered, "AgentgatewayPolicy", f"ai-openrouter-{entry}-processing")["spec"]["traffic"]
                    for processor in traffic["extProc"]["conditional"]:
                        expression = processor["policy"]["metadataContext"]["neurwerk.destination_policy"]["destination_policy"]
                        policy = json.loads(expression.split(".merge(", 1)[0])
                        self.assertEqual(policy["image_modes"], {
                            "example-router": "block", "image-model": "forward-normalized",
                        })
                        self.assertEqual(policy["document_modes"], {
                            "example-router": "block", "image-model": "block",
                        })

    def test_explicit_invalid_model_override_is_still_rejected(self):
        values, binding = self.values()
        binding["models"][1]["supportsImages"] = False
        failed = render("agentgateway", values, check=False)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn('model "image-model" forward-normalized requires supportsImages:true', failed.stderr)


class EndpointRoutingTests(unittest.TestCase):
    evaluate = ApprovedOidcTests.evaluate

    @classmethod
    def setUpClass(cls):
        cls.values = binding_values()
        binding = cls.values["external-api-providers"].pop(0)
        cls.values["external-subscription-providers"] = [binding]
        binding["routes"]["api"]["path"] = "/openai/codex"
        binding.update(upstreamURL="https://chatgpt.com/backend-api/codex",
                       credentialSources=["override"], profiles=["openai-codex-responses-v1"])
        binding.pop("authSecret")
        cls.rendered = render("agentgateway", cls.values)

    def test_codex_upgrade_requires_exact_native_path_and_frozen_override(self):
        values = copy.deepcopy(self.values)
        values["external-subscription-providers"][0].update(websocket=True, billingMode="included")
        rendered = render("agentgateway", values)
        config = json.loads(resource(rendered, "ConfigMap", "monitor-agentgateway-extproc-websocket")["data"]["bindings.json"])
        self.assertTrue(config["bindings"]["openai"]["subscription"])
        for listener, entry, mode, path in [
            ("api-bindings", "api", "api", "/openai/codex/v1/responses"),
            ("inspect-openai", "proxy", "forward_proxy", "/backend-api/codex/responses"),
        ]:
            with self.subTest(entry=entry):
                name = f"ws-in-openai-{entry}"
                rule, = resource(rendered, "HTTPRoute", name)["spec"]["rules"]
                self.assertEqual(rule["matches"], [{"method": "GET", "path": {"type": "Exact", "value": path}}])
                self.assertEqual(rule["backendRefs"], [{"name": "monitor-agentgateway-extproc-service",
                                                        "namespace": "monitor-agentgateway-extproc", "port": 9001}])
                traffic = resource(rendered, "AgentgatewayPolicy", name)["spec"]["traffic"]
                admission = resource(rendered, "AgentgatewayPolicy", f"ai-admission-{listener}")["spec"]["traffic"]
                gate = admission["authorization"]["policy"]["matchExpressions"][0]
                auth = traffic["authorization"]["policy"]["matchExpressions"][0]
                identity = {"contract_version": 1, "principal_id": "test-user", "credential_id": "test-key",
                            "credential_kind": "personal", "permissions": ["llm:invoke"], "entry_mode": mode,
                            "policy_revision": config["policy_revision"], "path": path, "method": "GET",
                            "provider_credential_source": "override", "provider_headers": ["authorization"],
                            "provider_header_counts": {"authorization": 1}}
                request = {"method": "GET", "host": "chatgpt.com", "path": path, "pathAndQuery": path,
                           "headers": {"upgrade": "websocket", "connection": "Upgrade", "sec-websocket-version": "13",
                                       "sec-websocket-key": "a" * 22 + "==", "authorization": "Bearer synthetic"}}
                proof = "2000000000." + "a" * 64
                context = {"jwt": {}, "extauthz": dict(identity, key_proof=proof),
                           "metadata": {"neurwerk_identity": identity}, "request": request}
                self.assertTrue(self.evaluate(gate, context))
                self.assertTrue(self.evaluate(auth, context))
                for invalid in ({}, {"key_proof": ""}, {"key_proof": proof.upper()}, {"key_proof": proof[:-1]}):
                    self.assertFalse(self.evaluate(auth, dict(context, extauthz={**identity, **invalid})))
                for bad in ({"pathAndQuery": path + "?model=forged"}, {"method": "POST"},
                            {"headers": dict(request["headers"], upgrade="other")}):
                    changed = dict(context, request={**request, **bad})
                    self.assertFalse(self.evaluate(gate, changed))
                    self.assertFalse(self.evaluate(auth, changed))
                for bad in ({"provider_headers": []}, {"provider_credential_source": "global"},
                            {"policy_revision": "stale"}, {"entry_mode": "other"}):
                    changed = dict(context, metadata={"neurwerk_identity": {**identity, **bad}})
                    self.assertFalse(self.evaluate(auth, changed))
                post = resource(rendered, "AgentgatewayPolicy", f"ai-openai-{entry}-processing")["spec"]["traffic"]
                self.assertFalse(self.evaluate(post["authorization"]["policy"]["matchExpressions"][0], context))

    def test_exact_custom_path_admission_and_trusted_context(self):
        for listener, path, prefix in [
            ("api-bindings", "/openai/codex/v1/responses", "/openai/codex"),
            ("inspect-openai", "/backend-api/codex/responses", None),
        ]:
            traffic = resource(self.rendered, "AgentgatewayPolicy", f"ai-admission-{listener}")["spec"]["traffic"]
            context = {"jwt": {}, "extauthz": {
                "contract_version": 1, "request_id": "test-request", "principal_id": "test-user",
                "credential_id": "test-key", "credential_kind": "personal", "permissions": ["llm:invoke"],
            }, "request": {"path": path, "host": "chatgpt.com", "method": "POST", "headers": {
                "authorization": "Bearer provider-synthetic", "authorization-neurwerk": "Bearer platform-synthetic",
             }}}
            context["source"] = {"connectHeaders": {}}
            expression = traffic["authorization"]["policy"]["matchExpressions"][0]
            self.assertTrue(self.evaluate(expression, context))
            selected = [entry for entry in traffic["transformation"]["conditional"]
                        if self.evaluate(entry["condition"], context)]
            self.assertEqual(len(selected), 1)
            env = Environment()
            shared = selected[0]["policy"]["request"]["metadata"]["neurwerk_identity"]
            self.assertIn('"path": request.path, "method": request.method', shared)
            entry = "api" if listener == "api-bindings" else "proxy"
            processing = resource(self.rendered, "AgentgatewayPolicy", f"ai-openai-{entry}-processing")["spec"]["traffic"]
            metadata = processing["extProc"]["conditional"][0]["policy"]["metadataContext"]["neurwerk.destination_policy"]["request_context"]
            identity = {"request_id": "test-request", "principal_id": "test-user",
                        "contract_version": 1, "entry_mode": "api" if entry == "api" else "forward_proxy",
                        "credential_context_version": "1", "credential_id": "test-key",
                        "credential_kind": "personal", "permissions": ["llm:invoke"],
                        "standard_oidc": False, "provider_headers": ["authorization"], "provider_credential_source": "override",
                        "provider_header_counts": {"authorization": 1}, "path": path, "method": "POST",
                        "policy_revision": re.search(r'policy_revision == "([a-f0-9]+)"', processing["authorization"]["policy"]["matchExpressions"][0]).group(1)}
            admitted = env.program(env.compile(metadata)).evaluate(
                {"metadata": json_to_cel({"neurwerk_identity": identity})})
            self.assertEqual(admitted["binding_id"], "openai")
            self.assertEqual(admitted["protocol_profile"], "openai-codex-responses-v1")
            if prefix:
                self.assertEqual(admitted["api_path_prefix"], prefix)
                self.assertEqual(path.removeprefix(str(admitted["api_path_prefix"])), "/v1/responses")
            else:
                self.assertNotIn("api_path_prefix", admitted)
            for wrong in ["/v1/responses", "/bindings/openai/v1/responses", path + "/extra",
                          path.replace("/responses", "//responses"), "/openai/api/v1/responses"]:
                with self.subTest(listener=listener, path=wrong):
                    identity["path"] = wrong
                    self.assertFalse(self.evaluate(processing["authorization"]["policy"]["matchExpressions"][0], {
                        "jwt": {}, "metadata": {"neurwerk_identity": identity},
                    }))

    def test_codex_api_prefix_survives_until_native_routing(self):
        for mode, incoming, expected in [
            ("api", "/openai/codex/v1/responses", "/openai/codex/v1/responses"),
            ("proxy", "/backend-api/codex/responses", "/v1/responses"),
        ]:
            policy = resource(self.rendered, "AgentgatewayPolicy", f"ai-openai-{mode}-processing")["spec"]["traffic"]
            self.assertEqual(policy["phase"], "PostRouting")
            path = incoming
            branches = policy["transformation"]["conditional"]
            self.assertEqual(len(branches), 1)
            self.assertIn(incoming, branches[0]["condition"])
            for header in branches[0]["policy"]["request"].get("set", []):
                if header["name"] == ":path":
                    env = Environment()
                    path = str(env.program(env.compile(header["value"])).evaluate({}))
            self.assertEqual(path, expected)
            route = resource(self.rendered, "HTTPRoute", f"ai-openai-{mode}")["spec"]["rules"][0]
            prefix = route["matches"][0]["path"]["value"].rstrip("/")
            self.assertEqual(path.removeprefix(prefix), "/v1/responses")

    def test_malformed_and_overlapping_prefixes_fail_render(self):
        for prefix in ["", "/openai/api/", "/openai/api/v1", "/openai/../api",
                       "/openai//api", "/bindings/mcp-example", "/openai/api?x=1", 3]:
            with self.subTest(prefix=prefix):
                values = copy.deepcopy(self.values)
                values["external-subscription-providers"][0]["routes"]["api"]["path"] = prefix
                self.assertNotEqual(render("agentgateway", values, check=False).returncode, 0)
        for prefix in ["/openai/codex", "/openai", "/openai/codex/nested"]:
            with self.subTest(overlap=prefix):
                values = copy.deepcopy(self.values)
                values["external-api-providers"][0]["routes"]["api"]["path"] = prefix
                self.assertNotEqual(render("agentgateway", values, check=False).returncode, 0)

    def test_external_route_reaches_custom_legacy_and_mcp_mounts(self):
        for legacy, mcp in [(False, False), (True, False), (False, True), (True, True)]:
            with self.subTest(legacy=legacy, mcp=mcp):
                values = copy.deepcopy(self.values)
                for binding in configured_providers(values):
                    if binding["routes"]["api"]["enabled"] and binding["id"] != "openai" and not legacy:
                        binding["routes"]["api"]["path"] = f"/{binding['id']}/api"
                if mcp:
                    servers = ["brave", "context7", "github"]
                    values["mcp-servers"] = {"enabled": True, "studioSetup": {"enabled": True}, "contextforgeRoutesEnabled": servers,
                                     "catalog": {"presets": {name: {"enabled": True} for name in servers}}}
                    values["mcp-servers"]["catalog"]["presets"]["github"]["registration"] = {"oauth": {
                        "client_id": "example-app", "redirect_uri": "https://studio.example.com/oauth/callback"}}
                    values["authKeycloak"]["agentgatewayClientRoles"].extend(
                        f"mcp:{name}:invoke" for name in servers)
                rendered = render("agentgateway", values)
                external = resource(rendered, "HTTPRoute", "infra-agentgateway-external-httproute")["spec"]
                matches = [match["path"] for rule in external["rules"] for match in rule["matches"]]
                prefixes = [match["value"] for match in matches]
                self.assertTrue(all(match["type"] == "PathPrefix" for match in matches))
                self.assertEqual(len(prefixes), len(set(prefixes)))
                self.assertNotIn("/", prefixes)
                self.assertEqual(any(prefix.startswith("/bindings/") for prefix in prefixes), legacy)
                self.assertEqual("/mcp" in prefixes, mcp)
                for left in prefixes:
                    self.assertFalse(any(right != left and right.startswith(left + "/") for right in prefixes))
                for binding in configured_providers(values):
                    if not binding["routes"]["api"]["enabled"]:
                        continue
                    internal = resource(rendered, "HTTPRoute", f"ai-{binding['id']}-api")["spec"]
                    prefix = internal["rules"][0]["matches"][0]["path"]["value"]
                    operation = {"openai-codex-responses-v1": "/v1/responses",
                                 "anthropic-messages-v1": "/v1/messages"}.get(
                                     binding["profiles"][0], "/v1/chat/completions")
                    path = prefix + operation
                    self.assertEqual(sum(path.startswith(edge + "/") for edge in prefixes), 1)
                if mcp:
                    catalog = json.loads(resource(rendered, "ConfigMap", "agentgateway-catalog-config-map")["data"]["catalog.json"])
                    for name in servers:
                        path = f"/mcp/{name}"
                        route = resource(rendered, "HTTPRoute", f"mcp-{name}-route")["spec"]
                        self.assertEqual(route["rules"][0]["matches"], [{"path": {"type": "Exact", "value": path}}])
                        self.assertEqual(sum(path.startswith(edge + "/") for edge in prefixes), 1)
                        owner = next(entry for entry in catalog["mcp-servers"] if entry["id"] == f"mcp-{name}")
                        endpoint = owner["routes"][0]
                        self.assertEqual(endpoint["url"], f"https://agentgateway.lint.example{path}")
                        self.assertEqual(endpoint["caller_auth_modes"], ["neurwerk_bearer", "oidc_bearer"])
                        policy = resource(rendered, "AgentgatewayPolicy", f"mcp-{name}-policy")["spec"]["traffic"]
                        expression = policy["authorization"]["policy"]["matchExpressions"][0]
                        identity = {"contract_version": 1, "entry_mode": "api", "principal_id": "test-user",
                                    "permissions": ["llm:invoke", f"mcp:{name}:invoke"], "provider_headers": [],
                                    "policy_revision": catalog["policy_revision"], "provider_credential_source": "none"}
                        for method in ["POST", "GET", "DELETE"]:
                            for candidate, expected in [(path, True), (f"/bindings/mcp-{name}/mcp", False),
                                                        (path + "/", False), (path + "/extra", False)]:
                                identity.update(path=candidate, method=method)
                                self.assertEqual(self.evaluate(expression, {
                                    "jwt": {}, "metadata": {"neurwerk_identity": identity},
                                }), expected)
                            identity.update(path=path, permissions=["llm:invoke"])
                            self.assertFalse(self.evaluate(expression, {
                                "jwt": {}, "metadata": {"neurwerk_identity": identity},
                            }))
                            identity["permissions"] = [f"mcp:{name}:invoke"]
                            self.assertFalse(self.evaluate(expression, {
                                "jwt": {}, "metadata": {"neurwerk_identity": identity},
                            }))
                            identity["permissions"] = ["llm:invoke", f"mcp:{name}:invoke"]

    def test_included_billing_requires_fixed_override_codex(self):
        values = copy.deepcopy(self.values)
        values["external-subscription-providers"][0]["billingMode"] = "included"
        render("agentgateway", values)
        for override in [
            {"billingMode": "free"}, {"billingMode": None},
            {"profiles": ["openai-responses-v1"]},
            {"upstreamURL": "https://chatgpt.com/backend-api/other"},
            {"credentialSources": ["global"], "authSecret": "example-openai-key"},
            {"credentialSources": ["override", "global"], "authSecret": "example-openai-key"},
        ]:
            with self.subTest(override=override):
                invalid = copy.deepcopy(values)
                invalid["external-subscription-providers"][0].update(override)
                self.assertNotEqual(render("agentgateway", invalid, check=False).returncode, 0)


class InspectedGatewayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enabled = render("agentgateway", binding_values())

    def test_retired_listener_and_unbound_routes_are_absent(self):
        result = render("agentgateway")
        listeners = resource(result, "Gateway", "infra-agentgateway-gateway")["spec"]["listeners"]
        self.assertEqual([entry["name"] for entry in listeners], ["api-bindings"])
        self.assertNotIn("infra-agentgateway-auth-ag-policy", result.stdout)
        route = resource(result, "HTTPRoute", "infra-agentgateway-external-httproute")
        self.assertTrue(all(match["path"]["value"].startswith("/bindings/") for rule in route["spec"]["rules"] for match in rule["matches"]))
        self.assertNotEqual(render("agentgateway", {"aiGateway": {"enabled": False}}, check=False).returncode, 0)

    def test_identity_is_separate_from_provider_credentials(self):
        values = binding_values()
        values["mcp-servers"] = {"enabled": True, "studioSetup": {"enabled": True}, "contextforgeRoutesEnabled": ["context7"],
                         "catalog": {"presets": {"context7": {"enabled": True}}}}
        values["authKeycloak"]["agentgatewayClientRoles"].append("mcp:context7:invoke")
        rendered = render("agentgateway", values)
        for listener, header, source, path in [
            ("api-bindings", "authorization", "request.headers", "/validate/neurwerk"),
            ("inspect-openai", "proxy-authorization", "source.connectHeaders", "/validate/proxy"),
            ("inspect-anthropic", "proxy-authorization", "source.connectHeaders", "/validate/proxy"),
            ("inspect-google", "proxy-authorization", "source.connectHeaders", "/validate/proxy"),
            ("inspect-openrouter", "proxy-authorization", "source.connectHeaders", "/validate/proxy"),
        ]:
            traffic = resource(rendered, "AgentgatewayPolicy", f"ai-admission-{listener}")["spec"]["traffic"]
            if listener == "api-bindings":
                self.assertIn("authorization-neurwerk", traffic["jwtAuthentication"]["location"]["expression"])
                self.assertIn(']) == 1', traffic["jwtAuthentication"]["location"]["expression"])
            else:
                self.assertNotIn("jwtAuthentication", traffic)
            auth = traffic["extAuth"]["conditional"][0]["policy"]["http"]
            self.assertEqual(auth["path"], json.dumps(path))
            self.assertEqual(auth["allowedRequestHeaders"], ["content-type"])
            self.assertEqual(set(auth["addRequestHeaders"]), {header, "x-request-id"})
            self.assertIn(f'{source}.raw()', auth["addRequestHeaders"][header])
            for expression in traffic["authorization"]["policy"]["matchExpressions"]:
                if listener == "api-bindings":
                    self.assertNotIn("source.connectHeaders", expression)
                else:
                    self.assertNotIn('x-neurwerk-credential-mode', expression)
            for conditional in traffic["transformation"]["conditional"]:
                for direction in ("request", "response"):
                    self.assertEqual(conditional["policy"][direction]["set"][0],
                                     {"name": "x-request-id", "value": "metadata.neurwerk_identity.request_id"})
                request = conditional["policy"]["request"]
                context = request["metadata"]["neurwerk_identity"]
                self.assertEqual(context.count("uuid()"), 1)
                self.assertIn('"provider_header_counts"', context)
                self.assertIn('"path": request.path, "method": request.method', context)
                if 'request.method == "GET"' in conditional["condition"]:
                    continue  # Discovery retains only the original platform credential for Bridge verification.
                self.assertIn("x-neurwerk-authorization", request["remove"])
                self.assertIn("proxy-authorization", request["remove"])
                self.assertIn("authorization-neurwerk", request["remove"])
        self.assertNotIn("infra-agentgateway-auth-ag-policy", self.enabled.stdout)

    def test_fixed_upstreams_models_and_no_global_fallback(self):
        models = [m for m in documents(self.enabled) if m["kind"] == "AgentgatewayModel" and m["metadata"]["name"].startswith("ai-")]
        self.assertEqual(len(models), 15)
        bindings = {item["id"]: item for item in configured_providers(binding_values())}
        for model in models:
            spec = model["spec"]
            binding = model["metadata"]["name"].split("-")[1]
            if spec["visibility"] == "Public":
                self.assertNotIn("provider", spec)
                self.assertNotIn("policies", spec)
                targets = spec["virtualModel"]["conditional"]["targets"]
                self.assertEqual(len(targets), len(bindings[binding]["credentialSources"]))
                self.assertTrue(all("when" in target for target in targets))
                self.assertNotIn("failover", spec["virtualModel"])
                continue
            self.assertEqual("auth" in spec["policies"], model["metadata"]["name"].endswith("-global"))
            self.assertNotIn("retry", spec["policies"])
            self.assertIn('extproc["neurwerk.request_context"].resolved_model', spec["policies"]["authorization"]["policy"]["matchExpressions"][0])
            self.assertIn("metadata.neurwerk_admission.all", spec["policies"]["authorization"]["policy"]["matchExpressions"][0])
            expected = bindings[binding]["models"][0]
            expression = spec["policies"]["authorization"]["policy"]["matchExpressions"][0]
            self.assertIn(f'.destination_id == "{expected["name"]}"', expression)
            self.assertIn(f'.resolved_model == "{expected["upstreamModel"]}"', expression)
            self.assertIn('.pii_policy == {"enabled":true}', expression)
            self.assertEqual(spec["policies"]["transformations"][0]["field"], "model")
            for parent in spec["parentRefs"]:
                self.assertEqual(parent["kind"], "HTTPRoute")
        for entry in ["openai-api", "openai-proxy", "anthropic-api", "anthropic-proxy", "google-proxy", "local-api"]:
            policy = resource(self.enabled, "AgentgatewayPolicy", f"ai-{entry}-processing")["spec"]["traffic"]
            self.assertEqual(policy["phase"], "PostRouting")
            self.assertEqual(policy["retry"], {"attempts": 1, "precondition": "false", "codes": []})
            processors = policy["extProc"]["conditional"]
            transformations = policy["transformation"]["conditional"]
            self.assertEqual(len(processors), len(transformations))
            for branch, transformation in zip(processors, transformations):
                processor = branch["policy"]
                self.assertEqual(processor["failureMode"], "FailClosed")
                self.assertEqual(processor["processingOptions"]["requestBodyMode"], "Buffered")
                self.assertFalse(processor["processingOptions"]["allowModeOverride"])
                metadata = processor["metadataContext"]["neurwerk.destination_policy"]
                self.assertEqual(set(metadata), {"contract_version", "request_context", "destination_policy", "model_bindings", "reroute_targets"})
                self.assertEqual(metadata["contract_version"], "6")
                self.assertEqual(branch["condition"], transformation["condition"])
                self.assertEqual(metadata["request_context"], transformation["policy"]["request"]["metadata"]["neurwerk_admission"])
                for model in json.loads(metadata["model_bindings"]).values():
                    self.assertEqual(set(model), {"upstream_model", "required_permissions", "content_tracing_enabled", "normalize_stream_created"})
                    self.assertIs(model["normalize_stream_created"], False)
                self.assertNotIn("uuid()", json.dumps(metadata))
                self.assertNotIn("request.headers", metadata["request_context"])

    def test_exact_host_inspection_and_private_exposure(self):
        gateway = resource(self.enabled, "Gateway", "infra-agentgateway-gateway")
        self.assertEqual(gateway["metadata"]["annotations"]["agentgateway.dev/internal-ports"], "443")
        listeners = {entry["name"]: entry for entry in gateway["spec"]["listeners"]}
        for name, host in [("openai", "provider.example.test"), ("anthropic", "anthropic.example.test"), ("google", "google.example.test")]:
            listener = listeners[f"inspect-{name}"]
            self.assertEqual(listener["hostname"], host)
            self.assertEqual(listener["port"], 443)
            self.assertEqual(listener["tls"]["options"]["agentgateway.dev/tls-certificate-source"], "DYNAMIC_CA")
            policy = resource(self.enabled, "AgentgatewayPolicy", f"ai-admission-inspect-{name}")["spec"]
            self.assertIn(f'request.host in ["{host}","{host}:443"]', policy["traffic"]["authorization"]["policy"]["matchExpressions"][0])
        service = resource(self.enabled, "Service", "infra-agentgateway-forward-proxy")["spec"]
        self.assertEqual(service["type"], "ClusterIP")
        self.assertEqual([port["port"] for port in service["ports"]], [8443])
        network = resource(self.enabled, "NetworkPolicy", "infra-agentgateway-data-plane-network-policy")["spec"]
        ports = [port["port"] for rule in network["ingress"] for port in rule["ports"]]
        self.assertIn(8443, ports)
        self.assertNotIn(443, ports)

    def test_single_catalog_and_metadata_only_telemetry(self):
        catalog_map = resource(self.enabled, "ConfigMap", "agentgateway-catalog-config-map")
        self.assertEqual(catalog_map["metadata"]["namespace"], "frontend-studio")
        catalog = json.loads(catalog_map["data"]["catalog.json"])
        self.assertEqual(catalog["schema_version"], 3)
        endpoints = {route["id"]: route for owner in catalog_owners(catalog) for route in owner["routes"]}
        self.assertEqual(endpoints["api-openai"]["url"], "https://agentgateway.lint.example/bindings/openai/v1")
        self.assertEqual(endpoints["api-openai"]["caller_auth_modes"], ["neurwerk_bearer", "oidc_bearer"])
        destination = next(entry for owner in catalog_owners(catalog) for entry in owner["destinations"] if entry["id"] == "example-chat")
        self.assertEqual(set(destination["endpoint_ids"]), {"api-openai", "api-openai-override", "forward-proxy"})
        modes = {entry["source"]: entry for entry in destination["credential_modes"]}
        self.assertEqual(modes["global"]["required_permissions"], ["provider:openai:global-use"])
        self.assertEqual(modes["override"]["required_permissions"], [])
        self.assertNotIn("agentgateway-status-config-map", self.enabled.stdout)
        self.assertNotIn("agentgateway-inspection-trust-config-map", self.enabled.stdout)
        self.assertTrue(all(operation["support"] == "unknown" for profile in catalog["profiles"] for operation in profile["operations"]))
        params = resource(self.enabled, "AgentgatewayParameters")["spec"]["rawConfig"]
        db = params["frontendPolicies"]["accessLog"]["database"]
        self.assertEqual(db["llm"], "metadata")
        tracing = params["config"]["tracing"]["fields"]["add"]
        stdout = params["frontendPolicies"]["accessLog"]["add"]
        accounting = {"agentgateway.user", "agentgateway.group", "neurwerk.credential_id", "neurwerk.credential_kind"}
        self.assertEqual(db["add"].keys() - tracing.keys(), accounting)
        self.assertTrue(accounting.isdisjoint(stdout))
        self.assertEqual(db["add"]["agentgateway.user"], params["config"]["standardAttributes"]["user"])
        for field, value in db["add"].items():
            if field not in accounting:
                self.assertEqual(tracing[field], value)
            self.assertNotIn("permissions", value)
            if field in {"neurwerk.stripped_credential_headers", "neurwerk.ignored_proxy_credential_headers", "neurwerk.credential_strip_reason"}:
                self.assertIn(".filter(h,", value)
                continue
            for raw_headers in ["request.headers", "response.headers", "source.connectHeaders"]:
                self.assertNotIn(raw_headers, value)
        self.assertIn('"unknown"', db["add"]["neurwerk.billing_classification"])
        self.assertIn("content_tracing_enabled", tracing["gen_ai.prompt"])
        self.assertNotIn("response.body", json.dumps(tracing))

    def test_langfuse_top_level_metadata_matches_native_accounting_allowlist(self):
        params = resource(self.enabled, "AgentgatewayParameters")["spec"]["rawConfig"]
        stdout = params["frontendPolicies"]["accessLog"]["add"]
        database = params["frontendPolicies"]["accessLog"]["database"]["add"]
        tracing = params["config"]["tracing"]["fields"]["add"]
        result = render("langfuse", namespace="monitor-langfuse")
        collector = yaml.safe_load(resource(result, "ConfigMap", "monitor-langfuse-otel-collector-config-map")["data"]["config.yaml"])
        self.assertEqual(collector["service"]["pipelines"]["traces"]["processors"], ["transform/langfuse_neurwerk", "batch"])
        transform = collector["processors"]["transform/langfuse_neurwerk"]
        self.assertEqual(transform["error_mode"], "propagate")
        group, = transform["trace_statements"]
        self.assertEqual(group["context"], "span")
        gateway_name = resource(self.enabled, "Gateway", "infra-agentgateway-gateway")["metadata"]["name"]
        self.assertEqual(group["conditions"], [f'resource.attributes["service.name"] == "{gateway_name}" and attributes["neurwerk.request_id"] != nil'])
        statements = group["statements"]
        fields = {
            "request_id", "entry_mode", "destination_kind", "destination_id", "provider_id", "binding_id",
            "protocol_profile", "operation_id", "provider_credential_source", "policy_revision",
            "requested_model", "resolved_model", "billing_classification", "token_usage_known", "cost_known",
            "dispatch_binding_id", "dispatch_destination_id", "request_text_inspection",
            "target_credential_mode", "dispatch_attempted", "request_outcome",
        }
        prefix = "langfuse.observation.metadata.neurwerk."
        targets = set(re.findall(r'set\(attributes\["([^\"]+)"\]', "\n".join(statements)))
        self.assertEqual(targets, {prefix + field for field in fields})
        self.assertEqual(len(statements), 45)
        for field in fields:
            key = f"neurwerk.{field}"
            self.assertEqual(database[key], stdout[key])
            self.assertEqual(database[key], tracing[key])
            target = prefix + field
            self.assertIn(f'delete_key(attributes, "{target}")', statements)
            setters = [statement for statement in statements if statement.startswith(f'set(attributes["{target}"]')]
            if field in {"token_usage_known", "cost_known", "dispatch_attempted"}:
                self.assertEqual(setters, [f'set(attributes["{target}"], {value}) where attributes["{key}"] == {value} or attributes["{key}"] == "{value}"'
                                           for value in ["true", "false"]])
            else:
                self.assertEqual(setters, [f'set(attributes["{target}"], attributes["{key}"]) where attributes["{key}"] != nil'])
            self.assertLess(statements.index(f'delete_key(attributes, "{target}")'), statements.index(setters[0]))
        for sink in (database, stdout, tracing):
            self.assertFalse(any(key.startswith(prefix) for key in sink))
        self.assertIn('"neurwerk.request_context" in extproc', database["neurwerk.destination_id"])
        self.assertIn('"neurwerk.request_context" in extproc', database["neurwerk.resolved_model"])
        self.assertIn("metadata.neurwerk_identity.request_id", database["neurwerk.request_id"])
        self.assertIn("metadata.neurwerk_admission.request_id", database["neurwerk.request_id"])
        self.assertNotIn("llm.requestModel", database["neurwerk.destination_id"])
        self.assertNotIn("credential_id", " ".join(statements))
        self.assertNotIn("credential_kind", " ".join(statements))

    def test_collector_rolls_when_its_configuration_changes(self):
        def checksum(values):
            result = render("langfuse", values, namespace="monitor-langfuse")
            pod = resource(result, "Deployment", "monitor-langfuse-otel-collector-deployment")["spec"]["template"]
            return pod["metadata"]["annotations"]["checksum/config"]

        original = checksum({})
        self.assertRegex(original, r"^[a-f0-9]{64}$")
        self.assertNotEqual(original, checksum({"monitorLangfuseWrapper": {"otelCollector": {"ports": {"http": 5321}}}}))

    def test_api_only_catalog_and_disabled_binding(self):
        values = binding_values()
        values["aiGateway"]["proxy"]["enabled"] = False
        for binding in configured_providers(values):
            binding["routes"]["inspected"]["enabled"] = False
        values["external-api-providers"][1]["enabled"] = False
        values["external-api-providers"][2]["enabled"] = False
        result = render("agentgateway", values)
        catalog = json.loads(resource(result, "ConfigMap", "agentgateway-catalog-config-map")["data"]["catalog.json"])
        endpoints = {route["id"] for owner in catalog_owners(catalog) for route in owner["routes"]}
        self.assertNotIn("forward-proxy", endpoints)
        self.assertNotIn("api-anthropic", endpoints)
        self.assertNotIn("ai-anthropic-api", result.stdout)

    def test_public_binding_selects_source_without_reading_or_falling_back_on_token(self):
        traffic = resource(self.enabled, "AgentgatewayPolicy", "ai-admission-api-bindings")["spec"]["traffic"]
        processing = resource(self.enabled, "AgentgatewayPolicy", "ai-openai-api-processing")["spec"]["traffic"]
        context = processing["extProc"]["conditional"][0]["policy"]["metadataContext"]["neurwerk.destination_policy"]["request_context"]
        self.assertIn('"provider_credential_source": (metadata.neurwerk_identity.provider_credential_source)', context)
        self.assertNotIn("request.headers", context)
        self.assertNotIn("response", context)
        gate = traffic["authorization"]["policy"]["matchExpressions"][0]
        self.assertNotIn("request.path", gate)
        self.assertNotIn("provider:openai:global-use", gate)
        route = processing["authorization"]["policy"]["matchExpressions"][0]
        self.assertIn('metadata.neurwerk_identity.provider_credential_source == "global"', route)
        self.assertIn('"provider:openai:global-use" in metadata.neurwerk_identity.permissions', route)
        self.assertIn('metadata.neurwerk_identity.provider_header_counts[h] == 1', route)

    def test_canonical_catalog_contains_only_bound_models(self):
        values = binding_values()
        values["guardrails"] = {"llmPolicyEngine": {"models": [{
            "name": "example-chat", "model": "provider-chat", "provider": "OpenAI", "baseURL": "https://provider.example.test/v1",
        }]}}
        result = render("agentgateway", values)
        catalog = json.loads(resource(result, "ConfigMap", "agentgateway-catalog-config-map")["data"]["catalog.json"])
        self.assertEqual(sum(entry["id"] == "example-chat" for owner in catalog_owners(catalog) for entry in owner["destinations"]), 1)
        self.assertNotIn("legacy-api", json.dumps(catalog))

    def test_google_only_admits_exact_model_operation_paths(self):
        traffic = resource(self.enabled, "AgentgatewayPolicy", "ai-admission-inspect-google")["spec"]["traffic"]
        self.assertEqual(len(traffic["transformation"]["conditional"]), 2)
        processing = resource(self.enabled, "AgentgatewayPolicy", "ai-google-proxy-processing")["spec"]["traffic"]
        variants = processing["transformation"]["conditional"]
        self.assertEqual(len(variants), 2)
        for variant, operation in zip(variants, ["generateContent", "streamGenerateContent"]):
            self.assertIn(f'"/v1beta/models/example-gemini:{operation}"', variant["condition"])
            self.assertIn(f'"/v1beta/models/provider-gemini:{operation}"', variant["condition"])
            self.assertNotIn("startsWith", variant["condition"])
            self.assertIn(f'"operation_id": "{operation}"', variant["policy"]["request"]["metadata"]["neurwerk_admission"])
        models = [m["spec"] for m in documents(self.enabled) if m["kind"] == "AgentgatewayModel"
                  and m["metadata"]["name"].startswith("ai-google-") and m["spec"]["visibility"] == "Public"]
        self.assertEqual({model["match"]["model"] for model in models}, {"example-gemini", "provider-gemini"})
        self.assertEqual(models[0]["virtualModel"], models[1]["virtualModel"])

    def test_revision_tracks_effective_policy_and_not_provider_secret_contents(self):
        def catalog(values):
            result = render("agentgateway", values)
            return json.loads(resource(result, "ConfigMap", "agentgateway-catalog-config-map")["data"]["catalog.json"])

        values = binding_values()
        original = catalog(values)
        values["external-api-providers"][0]["models"][0]["contentTracingEnabled"] = True
        self.assertNotEqual(original["policy_revision"], catalog(values)["policy_revision"])
        values = binding_values()
        values["infraAgentgatewayWrapperSecrets"]["databasePassword"] = "different-synthetic-password"
        values["infraAgentgatewayWrapperSecrets"]["providerCredentials"]["example-openai-key"] = "rotated-synthetic-credential"
        self.assertEqual(original, catalog(values))
        values = binding_values()
        values["external-api-providers"].append({"id": "future", "enabled": False})
        self.assertEqual(original, catalog(values))

    def test_unsafe_or_ambiguous_bindings_fail_render(self):
        mutations = [
            ("override-only secret", lambda v: v["external-api-providers"][0].update(credentialSources=["override"])),
            ("missing provider role", lambda v: v["authKeycloak"]["agentgatewayClientRoles"].remove("provider:openai:global-use")),
            ("duplicate inspection host", lambda v: v["external-api-providers"][1].update(upstreamURL="https://provider.example.test/v1")),
            ("unsupported browser profile", lambda v: v["external-api-providers"][0].update(profiles=["chatgpt-web-v1"])),
            ("unverified provider TLS", lambda v: v["external-api-providers"][0].update(upstreamURL="http://provider.example.test/v1")),
            ("injected URL credentials", lambda v: v["external-api-providers"][0].update(upstreamURL="https://key@provider.example.test/v1")),
            ("internal port collision", lambda v: v["aiGateway"].update(apiPort=443)),
            ("advertised API without HTTPS route", lambda v: v.update(externalGateway={"enabled": False})),
            ("retry override", lambda v: v["external-api-providers"][0].update(retries=3)),
            ("removed local flag", lambda v: v["self-hosted-api-providers"][0].update(local=False)),
            ("invalid upstream port", lambda v: v["self-hosted-api-providers"][0].update(upstreamURL="http://local.example.test:99999/v1")),
            ("ambiguous alias", lambda v: v["external-api-providers"][0]["models"].append({"name": "provider-chat", "upstreamModel": "another-model"})),
            ("unqualified Google API mount", lambda v: v["external-api-providers"][2]["routes"]["api"].update(enabled=True)),
            ("provider/profile mismatch", lambda v: v["external-api-providers"][0].update(profiles=["anthropic-messages-v1"])),
            ("old per-source endpoint schema", lambda v: v["external-api-providers"][0].update(credentialSource="global")),
            ("duplicate canonical model", lambda v: v["external-api-providers"][1]["models"][0].update(name="example-chat")),
        ]
        for label, mutate in mutations:
            with self.subTest(label=label):
                values = binding_values()
                mutate(values)
                self.assertNotEqual(render("agentgateway", values, check=False).returncode, 0)


if __name__ == "__main__":
    unittest.main()
