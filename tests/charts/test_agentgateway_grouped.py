"""Grouped ownership, scoped discovery and bounded native policy growth."""

import copy
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path

import yaml
from celpy import Environment, celtypes, json_to_cel
from celpy.adapter import CELJSONEncoder

import test_agentgateway_inspection as inspection
from helm import ROOT, documents, env_value, render, resource
from test_agentgateway_inspection import (
    PROVIDER_GROUPS,
    binding_values,
    catalog_owners,
)


CHALLENGE_IMAGE = "ghcr.io/neurwerk/k8s-stack-agentgateway-extproc:0.33.0@sha256:" + "a" * 64


def capacity_values(count, inspected=0):
    values = binding_values()
    values["self-hosted-api-providers"] = []
    values["external-api-providers"] = [{
        "id": f"provider-{i}", "enabled": True, "providerId": "openai",
        "upstreamURL": f"https://provider-{i}.example.test/v1",
        "credentialSources": ["override"],
        "routes": {"api": {"enabled": True, "path": f"/provider-{i}/api"},
                   "inspected": {"enabled": i < inspected}},
        "profiles": ["openai-chat-completions-v1"],
        "models": [{"name": f"model/{i}", "upstreamModel": f"upstream-{i}"}],
    } for i in range(count)]
    values["authKeycloak"]["agentgatewayClientRoles"] = ["llm:invoke", *[
        f"model:model/{i}:invoke" for i in range(count)]]
    values["aiGateway"]["proxy"]["enabled"] = inspected > 0
    return values


def catalog(result):
    return json.loads(resource(result, "ConfigMap", "agentgateway-catalog-config-map")["data"]["catalog.json"])


class GroupedGatewayTests(unittest.TestCase):
    evaluate = inspection.ApprovedOidcTests.evaluate

    def test_challenged_proxy_without_copilot_and_reserved_ports(self):
        values = capacity_values(1, inspected=1)
        proxy = values["aiGateway"]["proxy"]
        values["infraAgentgatewayWrapper"] = {"forwardProxy": {"image": CHALLENGE_IMAGE}}
        legacy = render("agentgateway", values)
        self.assertNotIn("forward-proxy-policy", legacy.stdout)
        self.assertNotIn('source.connectHeaders["x-neurwerk-tunnel"]', legacy.stdout)
        proxy["challenge"] = True
        result = render("agentgateway", values)
        data = resource(result, "ConfigMap", "forward-proxy-policy")["data"]
        policy = json.loads(data["destinations.json"])
        backend = resource(result, "AgentgatewayPolicy", "infra-agentgateway-extproc-backend")
        timeout = backend["spec"]["backend"]["http"]["requestTimeout"]
        self.assertGreater(policy["idleSeconds"], int(timeout.removesuffix("s")))
        self.assertEqual(policy["revision"], catalog(result)["policy_revision"])
        self.assertEqual(policy["inspect"], ["provider-0.example.test"])
        self.assertNotIn("publicExcept", policy)
        params = resource(result, "AgentgatewayParameters", "infra-agentgateway-parameters")["spec"]
        raw = params["rawConfig"]
        for fields in (raw["frontendPolicies"]["accessLog"], raw["config"]["tracing"]["fields"]):
            self.assertTrue({"http.path", "url.path", "url.query", "url.full"} <= set(fields["remove"]))
            self.assertFalse(set(fields["remove"]) & fields["add"].keys())
        self.assertNotIn("clients.json", resource(result, "ConfigMap", "monitor-agentgateway-extproc-websocket")["data"])
        self.assertFalse(catalog(result)["external-subscription-providers"])
        self.assertFalse(any("copilot" in obj["metadata"]["name"] for obj in documents(result)
                             if obj["kind"] in {"Gateway", "AgentgatewayPolicy", "HTTPRoute"}))
        for port in (3129, 3130):
            proxy["port"] = port
            self.assertNotEqual(render("agentgateway", values, check=False).returncode, 0)
        proxy.update(enabled=False, port=8443)
        self.assertIn("requires an enabled proxy listener", render("agentgateway", values, check=False).stderr)

    def test_proxy_accounting_identity_is_not_diagnostic_output(self):
        values = capacity_values(1, inspected=1)
        custom = {
            "fixture.session": 'request.headers["x-session-id"]',
            "fixture.reference": "extauthz.credential_id",
            "langfuse.user.id": 'request.headers["x-user-id"]',
        }
        values["infraAgentgatewayWrapper"] = {
            "forwardProxy": {"image": CHALLENGE_IMAGE},
            "tracing": {"fields": {"add": custom, "remove": ["fixture.remove"]}},
        }
        legacy = resource(render("agentgateway", values), "AgentgatewayParameters")["spec"]["rawConfig"]
        self.assertEqual(legacy["config"]["tracing"]["fields"]["add"]["fixture.session"], custom["fixture.session"])
        values["aiGateway"]["proxy"]["challenge"] = True
        fixture = yaml.safe_load((ROOT / "tests/live/agentgateway/controller/chat-values.yaml").read_text())
        for mixed in (False, True):
            if mixed:
                values["aiGateway"]["copilotProxy"] = fixture["aiGateway"]["copilotProxy"]
                values["external-subscription-providers"] = fixture["external-subscription-providers"]
                values["authKeycloak"]["agentgatewayClientRoles"] += fixture["authKeycloak"]["agentgatewayClientRoles"][1:]
            result = render("agentgateway", values)
            name = "copilot-forward-proxy" if mixed else "infra-agentgateway-parameters"
            raw = resource(result, "AgentgatewayParameters", name)["spec"]["rawConfig"]
            access = raw["frontendPolicies"]["accessLog"]
            trace = raw["frontendPolicies"]["tracing"] if mixed else raw["config"]["tracing"]["fields"]
            if not mixed:
                self.assertIn("fixture.remove", trace["remove"])
                self.assertEqual(access["add"]["studio_mcp"], legacy["frontendPolicies"]["accessLog"]["add"]["studio_mcp"])
                self.assertEqual(trace["add"]["langfuse.user.id"], raw["config"]["standardAttributes"]["user"])
                for field in ("operation", "server", "tool"):
                    self.assertIn(f"langfuse.observation.metadata.mcp.{field}", trace["add"])
                self.assertNotIn("langfuse.observation.metadata.mcp.session_id", trace["add"])
            for fields, additions in [(access, access["add"]), (trace, trace["attributes" if mixed else "add"])]:
                self.assertTrue({"agentgateway.user", "agentgateway.session", "gen_ai.response.id"} <= set(fields["remove"]))
                self.assertFalse({"neurwerk.credential_id", "neurwerk.credential_kind",
                                  "fixture.session", "fixture.reference"} & additions.keys())
                self.assertIn("neurwerk.request_id", additions)
            database = access["database"]["add"]
            env = Environment()
            key = env.program(env.compile(database["neurwerk.credential_id"]))
            metadata = {"neurwerk_admission": {"credential_id": "admitted"}}
            self.assertEqual(key.evaluate({"metadata": json_to_cel(metadata)}), "admitted")
            metadata["neurwerk_identity"] = {"credential_id": "authenticated"}
            self.assertEqual(key.evaluate({"metadata": json_to_cel(metadata)}), "authenticated")

    def test_client_catalog_revision_and_exact_sign_in_ownership(self):
        values = yaml.safe_load((ROOT / "tests/live/agentgateway/controller/chat-values.yaml").read_text())
        gateway = values["aiGateway"]
        initial = render("agentgateway", values)
        profile = "monitor-agentgateway-extproc-websocket"
        data = resource(initial, "ConfigMap", profile)["data"]
        revision = catalog(initial)["policy_revision"]
        self.assertEqual(json.loads(data["clients.json"])["policyRevision"], revision)
        self.assertEqual(json.loads(data["bindings.json"]), {"policy_revision": revision, "bindings": {}})
        missing = render("agentgateway-extproc", {"aiGateway": gateway}, check=False)
        self.assertIn("require the gateway client policy projection", missing.stderr)
        projected = render("agentgateway-extproc", yaml.safe_load(data["values.yaml"]))
        template = resource(projected, "Deployment")["spec"]["template"]
        self.assertEqual(template["metadata"]["annotations"]["neurwerk.com/ai-gateway-config"], revision)
        client_env, = [e for e in template["spec"]["containers"][0]["env"] if e["name"] == "EXTPROC_CLIENT_PROFILES"]
        self.assertEqual(client_env["valueFrom"]["configMapKeyRef"], {"name": profile, "key": "clients.json"})
        self.assertIn("copilot-read-api-github-com", initial.stdout)
        gateway["publicPassthrough"] = {"enabled": True, "reviewedHosts": ["github.com"]}
        legacy = render("agentgateway", values)
        self.assertEqual(resource(legacy, "AgentgatewayBackend", "copilot-connect")["spec"]["static"]["port"], 3129)
        gateway["publicPassthrough"]["reviewedHosts"] = ["api.github.com"]
        self.assertIn("reserved or blocked", render("agentgateway", values, check=False).stderr)
        gateway["copilotProxy"]["githubApiPassthrough"] = True
        self.assertIn("requires proxy.challenge", render("agentgateway", values, check=False).stderr)
        gateway["proxy"]["challenge"] = True
        values["infraAgentgatewayWrapper"] = {"forwardProxy": {"image": CHALLENGE_IMAGE}}
        passed = render("agentgateway", values)
        backend = resource(passed, "AgentgatewayBackend", "copilot-connect")
        self.assertEqual(backend["spec"]["static"], {"host": "127.0.0.1", "port": 3130})
        policy = json.loads(resource(passed, "ConfigMap", "forward-proxy-policy")["data"]["destinations.json"])
        self.assertEqual(policy["inspect"], ["api.githubcopilot.com"])
        self.assertNotIn("api.github.com", policy["publicExcept"])
        self.assertTrue({"api.githubcopilot.com", "api.enterprise.githubcopilot.com",
                         "api.openai.com", "api.deepseek.com", "private.example.test"} <= set(policy["publicExcept"]))
        guard = resource(passed, "AgentgatewayPolicy", "forward-proxy-destination")["spec"]
        self.assertEqual(guard["targetRefs"][0]["port"], 443)
        self.assertEqual(guard["frontend"]["networkAuthorization"]["action"], "Require")
        self.assertNotIn("copilot-read-api-github-com", passed.stdout)
        self.assertNotIn("ai-admission-copilot-api-github-com", passed.stdout)
        listeners = resource(passed, "Gateway", "copilot-forward-proxy")["spec"]["listeners"]
        self.assertNotIn("api.github.com", [listener.get("hostname") for listener in listeners])
        log = resource(passed, "AgentgatewayPolicy", "public-passthrough-log")["spec"]["frontend"]["accessLog"]
        removed = set(log["attributes"]["remove"])
        self.assertTrue({"agentgateway.user", "agentgateway.session", "connection.id", "request.id",
                         "src.addr", "endpoint", "error", "reason"} <= removed)
        self.assertNotIn("tls.sni", removed)
        self.assertIn({"name": "public_tunnel", "expression": "true"}, log["attributes"]["add"])
        self.assertNotEqual(catalog(passed)["policy_revision"], revision)
        gateway["publicPassthrough"]["reviewedHosts"].append("api.githubcopilot.com")
        self.assertIn("reserved or blocked", render("agentgateway", values, check=False).stderr)
        gateway["publicPassthrough"].update(reviewedHosts=[], blockedHosts=["blocked.example.org"])
        values["self-hosted-api-providers"] = [{
            "id": "offline", "enabled": False, "upstreamURL": "https://offline.example.org",
            "models": [{"name": "offline-model", "upstreamURL": "https://alternate.example.org/v1"}],
        }]
        gateway["selfHosted"] = {"transcription": {"upstreamURL": "https://audio.example.org"}}
        result = render("agentgateway", values)
        data = resource(result, "ConfigMap", "forward-proxy-policy")["data"]
        blocked = json.loads(data["destinations.json"])["publicExcept"]
        self.assertEqual(set(blocked), set(policy["publicExcept"]) | {
            "blocked.example.org", "offline.example.org", "alternate.example.org", "audio.example.org"})
        gateway["publicPassthrough"]["blockedHosts"].append("api.github.com")
        self.assertIn("reserved or blocked", render("agentgateway", values, check=False).stderr)

    def test_catalog_rejects_conflicting_provider_and_client_data(self):
        values = yaml.safe_load((ROOT / "tests/live/agentgateway/controller/chat-values.yaml").read_text())
        values["aiGateway"]["proxy"]["challenge"] = True
        values["infraAgentgatewayWrapper"] = {"forwardProxy": {"image": CHALLENGE_IMAGE}}

        def revision(result):
            expected = catalog(result)["policy_revision"]
            destinations = resource(result, "ConfigMap", "forward-proxy-policy")["data"]
            clients = resource(result, "ConfigMap", "monitor-agentgateway-extproc-websocket")["data"]
            self.assertEqual(json.loads(destinations["destinations.json"])["revision"], expected)
            self.assertEqual(json.loads(clients["clients.json"])["policyRevision"], expected)
            gateway = resource(result, "AgentgatewayParameters", "copilot-forward-proxy")["spec"]["deployment"]
            processor = resource(render("agentgateway-extproc", yaml.safe_load(clients["values.yaml"])), "Deployment")
            for deployment in (gateway, processor):
                template = deployment["spec"]["template"]
                self.assertEqual(template["metadata"]["annotations"]["neurwerk.com/ai-gateway-config"], expected)
            return expected

        with tempfile.TemporaryDirectory() as temp:
            chart = Path(temp) / "agentgateway"
            shutil.copytree(ROOT / "charts/agentgateway", chart)
            client = chart / "catalog/clients/visual-studio.yaml"
            provider = chart / "catalog/providers/github-copilot.yaml"
            original = yaml.safe_load(client.read_text())
            rule = yaml.safe_load(provider.read_text())
            for path, patch in [
                (client, {"credentials": ["override"]}),
                (client, {"discardHeaders": ["x-api-key"]}),
                (client, {"discardHeaders": ["editor-version"]}),
                (provider, {"discovery": rule["discovery"] | {"apiVersionPattern": "^[$"}}),
                (provider, {"clients": "visual-studio"}),
                (provider, {"signInHost": rule["subscriptionHosts"][0]}),
                (provider, {"discovery": rule["discovery"] | {"modelPaths": ["/responses"]}}),
            ]:
                with self.subTest(patch=patch):
                    saved = path.read_text()
                    path.write_text(yaml.safe_dump(yaml.safe_load(saved) | patch))
                    self.assertNotEqual(render(chart, values, check=False).returncode, 0)
                    path.write_text(saved)
            before = revision(render(chart, values))
            original["discardHeaders"].append("x-editor-instance")
            client.write_text(yaml.safe_dump(original))
            self.assertNotEqual(revision(render(chart, values)), before)
            provider.write_text(yaml.safe_dump(rule | {"clients": []}))
            self.assertNotEqual(revision(render(chart, values)), before)

        gateway = values["aiGateway"]
        private = gateway["copilotProxy"]
        private["allowedSourceCIDRs"].append("100.64.0.10/32")
        more_sources = revision(render("agentgateway", values))
        self.assertNotEqual(more_sources, before)
        private["allowedSourceCIDRs"].reverse()
        self.assertEqual(revision(render("agentgateway", values)), more_sources)
        private["traefikIngress"] = True
        ingress = revision(render("agentgateway", values))
        self.assertNotEqual(ingress, more_sources)
        gateway["publicPassthrough"] = {"enabled": True, "reviewedHosts": ["login.example.org"]}
        approved = revision(render("agentgateway", values))
        gateway["publicPassthrough"]["blockedCIDRs"] = ["203.0.113.8/32"]
        self.assertNotEqual(revision(render("agentgateway", values)), approved)

    def test_scoped_capture_requires_both_replicas_and_one_session_secret(self):
        project = "agentgateway-extproc"
        self.assertNotIn("request-capture-scope", render(project).stdout)
        session = {"enabled": True, "expiresAt": "2027-01-02T03:04:05Z"}
        values = {"ingressDebug": {"requestCapture": session}, "docling": {"enabled": False}}
        self.assertNotEqual(render(project, values, check=False).returncode, 0)
        identifier = "c" * 32
        session.update(sessionId=identifier, connectDiscovery=True, connectClusterUID="approved")
        result = render(project, values)
        processor = resource(result, "Deployment")["spec"]
        receiver = resource(result, "Job")["spec"]
        env = {e["name"] for e in processor["template"]["spec"]["containers"][0]["env"]}
        self.assertNotIn("EXTPROC_REQUEST_CAPTURE_EXPIRES", env)
        self.assertIn("EXTPROC_REQUEST_CAPTURE_V2_EXPIRES", env)
        hpa = resource(result, "HorizontalPodAutoscaler")["spec"]
        self.assertEqual((hpa["minReplicas"], hpa["maxReplicas"]), (2, 2))
        certs = [o for o in documents(result) if o["kind"] == "Certificate"
                 and o["metadata"]["name"].startswith("request-capture-")]
        self.assertEqual(len(certs), 4)
        secrets = set()
        for cert in certs:
            self.assertEqual(cert["metadata"]["labels"]["capture-id"], identifier)
            self.assertEqual(cert["spec"]["secretTemplate"]["labels"]["capture-id"], identifier)
            self.assertTrue(cert["spec"]["secretName"].endswith("-" + identifier))
            secrets.add(cert["spec"]["secretName"])
        delivery = resource(result, "ExternalSecret", "request-capture-connect-tls")["spec"]
        self.assertEqual(delivery["target"]["template"]["metadata"]["labels"]["capture-id"], identifier)
        self.assertEqual({e["remoteRef"]["key"] for e in delivery["data"]},
                         {"request-capture-connect-tls-" + identifier})
        for spec in (processor, receiver):
            pod = spec["template"]["spec"]
            self.assertTrue(any(v.get("secret", {}).get("secretName") in secrets for v in pod["volumes"]))
            volume, = [v for v in pod["volumes"] if v.get("secret", {}).get("secretName") ==
                       "request-capture-" + session["sessionId"]]
            mount, = [m for m in pod["containers"][0]["volumeMounts"] if m["name"] == volume["name"]]
            self.assertTrue(mount["readOnly"])
        self.assertEqual(processor["template"]["metadata"]["labels"]["capture-producer"], session["sessionId"])
        self.assertEqual(receiver["template"]["metadata"]["labels"]["capture-id"], session["sessionId"])
        values["monitorAgentgatewayExtproc"] = {"replicas": 1}
        self.assertNotEqual(render(project, values, check=False).returncode, 0)

    def test_effective_websocket_routes_enable_extproc_without_provider_values(self):
        values = binding_values()
        binding = values["external-api-providers"][0]
        binding["models"][0]["credentialSources"] = ["global"]
        name = "monitor-agentgateway-extproc-websocket"
        for opt_in, available in [(False, True), (True, True), (True, False)]:
            with self.subTest(opt_in=opt_in, available=available):
                binding["websocket"] = opt_in
                if not available:
                    values["infraAgentgatewayWrapperSecrets"]["providerCredentials"].pop(binding["authSecret"])
                enabled = opt_in and available
                gateway = render("agentgateway", values)
                config = resource(gateway, "ConfigMap", name)
                self.assertEqual(config["metadata"]["labels"]["reconcile.fluxcd.io/watch"], "Enabled")
                self.assertEqual(bool(json.loads(config["data"]["bindings.json"])["bindings"]), enabled)
                self.assertEqual(any(d["kind"] == "Certificate" and d["metadata"]["name"] == "infra-agentgateway-websocket"
                                     for d in documents(gateway)), enabled)
                generated = yaml.safe_load(config["data"]["values.yaml"])
                self.assertEqual(generated, {"monitorAgentgatewayExtproc": {"websocket": {"enabled": enabled}}})
                extproc = render("agentgateway-extproc", generated, value_files=())
                service = resource(extproc, "Service", "monitor-agentgateway-extproc-service")["spec"]
                pod = resource(extproc, "Deployment", "monitor-agentgateway-extproc-deployment")["spec"]["template"]["spec"]
                container = next(c for c in pod["containers"] if c["name"] == "extproc")
                self.assertEqual(env_value(extproc, "EXTPROC_WEBSOCKET__ENABLED"), str(enabled).lower())
                self.assertEqual(9001 in {p["port"] for p in service["ports"]}, enabled)
                self.assertEqual(9001 in {p["containerPort"] for p in container["ports"]}, enabled)
                volumes = {v["name"] for v in pod["volumes"] if v.get("configMap", {}).get("name") == name}
                self.assertEqual(any(m["name"] in volumes and m.get("readOnly") for m in container["volumeMounts"]), enabled)
                policy = resource(extproc, "NetworkPolicy", "monitor-agentgateway-extproc-network-policy")["spec"]
                for direction, port in [("ingress", 9001), ("egress", 8083)]:
                    self.assertEqual(port in {p["port"] for r in policy[direction] for p in r.get("ports", [])}, enabled)

    def test_copilot_inline_requires_its_own_inspected_engine(self):
        fixtures = ROOT / "tests/live/agentgateway/controller"
        values = yaml.safe_load((fixtures / "chat-values.yaml").read_text())
        gateway = values["aiGateway"]
        gateway["proxy"]["challenge"] = True
        gateway["publicPassthrough"] = {"enabled": True}
        values["infraAgentgatewayWrapper"] = {"forwardProxy": {"image": CHALLENGE_IMAGE}}
        roles = values["authKeycloak"]["agentgatewayClientRoles"]
        chat, = values["external-subscription-providers"]
        chat["models"].append({"name": "remote/github/copilot/subscription"})
        chat["websocket"] = True
        roles.append("model:remote/github/copilot/subscription:invoke")
        host = "proxy.business.githubcopilot.com"
        path = "/v1/engines/gpt-41-copilot/completions"
        profile = "github-copilot-inline-v1"
        grant = "model:remote/github/copilot/gpt-41-copilot:invoke"

        def tunnels(result):
            return json.loads(resource(result, "ConfigMap", "forward-proxy-policy")["data"]["destinations.json"])

        before = render("agentgateway", values)
        self.assertIn(host, tunnels(before)["publicExcept"])
        self.assertNotIn(host, tunnels(before)["inspect"])
        self.assertNotIn(profile, before.stdout)
        ordinary = chat["models"][0]
        suggestions = ("gpt-41-copilot", "gpt-4o-copilot", "copilot-nes-oct", "copilot-nes-xtab",
                       "copilot-nes-lysithea-24", "nes-callisto")
        for model in suggestions:
            canonical = f"remote/github/copilot/{model}"
            roles.append(f"model:{canonical}:invoke")
            for change in ({"upstreamModel": model}, {"name": canonical}):
                with self.subTest(change=change):
                    chat["models"][0] = ordinary | change
                    self.assertIn("Copilot suggestion models require their own binding",
                                  render("agentgateway", values, check=False).stderr)
            roles.pop()
        roles.append(grant)
        chat["models"][0] = ordinary
        gateway["copilotProxy"]["inferenceHosts"].append(host)
        self.assertNotEqual(render("agentgateway", values, check=False).returncode, 0)
        inline = yaml.safe_load((fixtures / "inline-binding.yaml").read_text())
        values["external-subscription-providers"].append(inline)

        result = render("agentgateway", values)
        policy = tunnels(result)
        self.assertIn(host, policy["inspect"])
        self.assertIn(host, policy["publicExcept"])
        self.assertNotIn("proxy.individual.githubcopilot.com", policy["inspect"])
        routes = [d["spec"] for d in documents(result)
                  if d["kind"] == "HTTPRoute" and d["spec"].get("hostnames") == [host]]
        self.assertEqual(len(routes), 2)
        matches = [m for r in routes for rule in r["rules"] for m in rule["matches"]]
        self.assertCountEqual(matches, [{"method": verb, "path": {"type": "Exact", "value": exact}}
                                        for verb, exact in [("GET", "/models"), ("POST", path)]])
        post, = [r["rules"][0] for r in routes if r["rules"][0]["matches"][0]["method"] == "POST"]
        backend = resource(result, "AgentgatewayBackend", post["backendRefs"][0]["name"])["spec"]
        self.assertEqual(backend["policies"]["tls"], {"sni": host, "verifySubjectAltNames": [host]})
        self.assertEqual(backend["policies"]["ai"]["routes"], {path: "Detect"})
        config = catalog(result)
        self.assertNotEqual(config["policy_revision"], catalog(before)["policy_revision"])
        chat_owner, inline_owner = config["external-subscription-providers"]
        self.assertEqual(inline_owner["routes"], chat_owner["routes"])
        model, = inline_owner["destinations"]
        self.assertEqual(model["profile_ids"], [profile])
        self.assertEqual(model["required_permissions"], ["llm:invoke", grant])
        self.assertEqual(model["credential_modes"], [{"source": "override", "required_permissions": []}])
        access = resource(result, "ConfigMap", "agentgateway-access-catalog")
        auto_grants = yaml.safe_load(access["data"]["values.yaml"])["authKeycloak"]["agentgatewayPublishedRoles"]["llm"]
        with self.subTest("explicit grants only"):
            self.assertIn("model:remote/github/copilot/gpt-5-mini:invoke", auto_grants)
            self.assertNotIn(grant, auto_grants)
        dynamic = [d["spec"]["policies"]["authorization"]["policy"]["matchExpressions"][0]
                   for d in documents(result) if d["kind"] == "AgentgatewayModel"
                   and d["spec"]["visibility"] == "Internal" and "c.resolved_model.matches" in str(d)]
        with self.subTest("no suggestion fallback"):
            self.assertTrue(dynamic)
            for expression in dynamic:
                for name in (*suggestions, ordinary["upstreamModel"]):
                    self.assertIn(json.dumps(name), expression)
        data = resource(result, "ConfigMap", "monitor-agentgateway-extproc-websocket")["data"]
        self.assertEqual(json.loads(data["clients.json"])["policyRevision"], config["policy_revision"])
        self.assertEqual(set(json.loads(data["bindings.json"])["bindings"]), {"copilot-chat:api.githubcopilot.com"})
        self.assertIn(config["policy_revision"], json.dumps(backend["policies"]["authorization"]))

        attachments = {"images": {"mode": "block"}}
        values["self-hosted-api-providers"] = binding_values()["self-hosted-api-providers"]
        roles.append("model:local-chat:invoke")
        for change, reason in [
            ({"attachments": attachments}, "Copilot inline is text-only"),
            ({"models": [inline["models"][0] | {"attachments": attachments}]}, "Copilot inline is text-only"),
            ({"models": [inline["models"][0] | {"supportsImages": True}]}, "Copilot inline is text-only"),
            ({"models": [inline["models"][0] | {"profiles": ["github-copilot-chat-v1"]}]},
             "unsupported fixed Copilot model profile"),
            ({"provider": "OpenAI"}, "Copilot requires its inspected route"),
            ({"catalogModels": ["missing"]}, "unknown catalog model"),
            ({"localReroute": "local-chat"}, "localReroute requires a global binding"),
        ]:
            with self.subTest(change=change):
                values["external-subscription-providers"][-1] = inline | change
                self.assertIn(reason, render("agentgateway", values, check=False).stderr)
        values["self-hosted-api-providers"] = []
        roles.remove("model:local-chat:invoke")
        for change in ({"enabled": False}, {"websocket": True}, {"upstreamURL": chat["upstreamURL"]},
                       {"profiles": ["github-copilot-chat-v1"]}, {"profiles": [profile, "github-copilot-chat-v1"]},
                       {"models": chat["models"]}, {"models": inline["models"] + chat["models"][:1]},
                       {"credentialSources": ["global"]}, *(
                           {"models": [inline["models"][0] | update]} for update in (
                               {"upstreamModel": "other"}, {"name": "other"}, {"contentTracingEnabled": True},
                               {"piiMode": "disabled"}, {"piiMode": "observe"}))):
            with self.subTest(change=change):
                values["external-subscription-providers"][-1] = inline | change
                self.assertNotEqual(render("agentgateway", values, check=False).returncode, 0)
        values["external-subscription-providers"][-1] = inline
        roles.remove(grant)
        self.assertIn("requires declared AgentGateway role", render("agentgateway", values, check=False).stderr)
        roles.append(grant)
        gateway["proxy"]["challenge"] = False
        self.assertNotEqual(render("agentgateway", values, check=False).returncode, 0)

    def test_copilot_websocket_pins_each_opted_in_origin(self):
        values = yaml.safe_load((ROOT / "tests/live/agentgateway/controller/chat-values.yaml").read_text())
        binding, = values["external-subscription-providers"]
        hosts = ["api.githubcopilot.com", "api.business.githubcopilot.com"]
        values["aiGateway"]["copilotProxy"]["inferenceHosts"] = hosts
        subscription = "remote/github/copilot/subscription"
        grant = f"model:{subscription}:invoke"
        values["authKeycloak"]["agentgatewayClientRoles"].append(grant)
        fixed, = binding["models"]
        fixed["profiles"] = ["github-copilot-chat-v1"]
        binding["models"].append({"name": subscription})
        binding["profiles"].append("github-copilot-messages-v1")
        self.assertNotIn("ws-in-copilot-chat", render("agentgateway", values).stdout)

        binding["websocket"] = True
        rendered = render("agentgateway", values)
        data = resource(rendered, "ConfigMap", "monitor-agentgateway-extproc-websocket")["data"]
        config = json.loads(data["bindings.json"])
        self.assertEqual(set(config["bindings"]), {f"copilot-chat:{host}" for host in hosts})
        roles = resource(rendered, "ConfigMap", "agentgateway-access-catalog")["data"]["values.yaml"]
        self.assertNotIn(grant, roles)
        routes = {d["metadata"]["name"]: d["spec"] for d in documents(rendered)
                  if d["kind"] == "HTTPRoute" and d["metadata"]["name"].startswith(("ws-in-", "ws-out-"))}
        self.assertEqual(len(routes), 4)
        for host in hosts:
            row = config["bindings"][f"copilot-chat:{host}"]
            self.assertEqual(row["upstream_authority"], host)
            self.assertEqual(row["paths"], {"forward_proxy:override": "/responses"})
            self.assertEqual(row["model_bindings"][subscription]["required_permissions"], ["llm:invoke", grant])
            # Keep even ineligible aliases reserved so they cannot fall through to subscription.
            self.assertEqual(row["model_bindings"][fixed["name"]]["allowed_profiles"], fixed["profiles"])
            name, = [n for n, r in routes.items() if r.get("hostnames") == [host]]
            listener = host.replace(".", "-")
            self.assertEqual(routes[name]["parentRefs"], [{"name": "copilot-forward-proxy", "sectionName": listener}])
            self.assertEqual(routes[name]["rules"][0]["matches"],
                             [{"method": "GET", "path": {"type": "Exact", "value": "/responses"}}])
            pre = resource(rendered, "AgentgatewayPolicy", f"ai-admission-copilot-{listener}")["spec"]["traffic"]
            self.assertIn('"/responses"', pre["authorization"]["policy"]["matchExpressions"][0])
            traffic = resource(rendered, "AgentgatewayPolicy", name)["spec"]["traffic"]
            handoff = traffic["transformation"]["request"]["set"][0]["value"]
            self.assertIn('"binding_id": "copilot-chat"', handoff)
            self.assertIn(f'"upstream_authority": "{host}"', handoff)
            path = f"/ws/{config['policy_revision']}/copilot-chat/override/{host}"
            name, = [n for n, r in routes.items() if r["rules"][0]["matches"] ==
                     [{"method": "GET", "path": {"type": "Exact", "value": path}}]]
            rule, = routes[name]["rules"]
            self.assertEqual(rule["filters"][0]["urlRewrite"], {
                "hostname": host, "path": {"type": "ReplaceFullPath", "replaceFullPath": "/responses"}})
            backend = resource(rendered, "AgentgatewayBackend", rule["backendRefs"][0]["name"])["spec"]
            self.assertEqual(backend["static"], {"host": host, "port": 443})
            self.assertEqual(backend["policies"]["tls"], {"sni": host, "verifySubjectAltNames": [host]})
            self.assertEqual(backend["policies"]["auth"], {"passthrough": {}})
            traffic = resource(rendered, "AgentgatewayPolicy", name)["spec"]["traffic"]
            expression, = traffic["authorization"]["policy"]["matchExpressions"]
            for credential, allowed in [("Bearer tid=fixture;exp=1:signature", True), ("token fixture", False)]:
                request = {"method": "GET", "path": path, "pathAndQuery": path, "headers": {
                    "upgrade": "websocket", "connection": "Upgrade", "sec-websocket-version": "13",
                    "sec-websocket-key": "a" * 22 + "==", "authorization": credential}}
                self.assertEqual(self.evaluate(expression, {
                    "request": request, "source": {"subjectCn": "monitor-agentgateway-extproc"}}), allowed)

    def test_private_websocket_listener_requires_client_ca_and_scoped_server_certificate(self):
        values = binding_values()
        values["external-api-providers"][0]["websocket"] = True
        rendered = render("agentgateway", values)
        gateway = resource(rendered, "Gateway", "infra-agentgateway-gateway")["spec"]
        frontend = gateway["tls"]["frontend"]
        self.assertEqual(frontend["default"], {})
        port, = frontend["perPort"]
        self.assertEqual(port["port"], 8083)
        validation = port["tls"]["validation"]
        self.assertEqual(validation["mode"], "AllowValidOnly")
        self.assertEqual(validation["caCertificateRefs"], [{"group": "", "kind": "ConfigMap", "name": "infra-openbao-ca-bundle"}])
        listener, = [item for item in gateway["listeners"] if item["port"] == 8083]
        self.assertEqual((listener["name"], listener["protocol"], listener["tls"]["mode"]), ("ws-upstream", "HTTPS", "Terminate"))
        cert = resource(rendered, "Certificate", "infra-agentgateway-websocket")["spec"]
        self.assertEqual(listener["tls"]["certificateRefs"], [{"kind": "Secret", "name": cert["secretName"]}])
        self.assertEqual(cert["dnsNames"], ["infra-agentgateway-gateway.infra-agentgateway.svc.cluster.local"])
        self.assertEqual(cert["usages"], ["server auth"])
        approval = resource(render("cert-manager/approval-policy"), "CertificateRequestPolicy",
                            "cert-manager-internal-agentgateway-websocket-server")["spec"]
        self.assertEqual(approval["selector"]["namespace"]["matchNames"], ["infra-agentgateway"])
        self.assertEqual(approval["selector"]["issuerRef"], cert["issuerRef"])
        self.assertEqual(approval["allowed"]["commonName"], {"value": cert["commonName"], "required": True})
        self.assertEqual(approval["allowed"]["dnsNames"], {"values": cert["dnsNames"], "required": True})
        self.assertEqual(approval["allowed"]["usages"], cert["usages"])
        self.assertFalse(approval["allowed"]["isCA"])

    def test_websocket_refresh_is_private_and_accepts_only_bounded_json(self):
        values = binding_values()
        values["external-api-providers"][0]["websocket"] = True
        rendered = render("agentgateway", values)
        path = "/validate/websocket"
        route, = [d["spec"] for d in documents(rendered) if d["kind"] == "HTTPRoute"
                  and any(m.get("path", {}).get("value") == path for r in d["spec"]["rules"] for m in r.get("matches", []))]
        self.assertEqual(route["parentRefs"], [{"name": "infra-agentgateway-gateway", "sectionName": "ws-upstream"}])
        rule, = route["rules"]
        self.assertEqual(rule["matches"], [{"method": "POST", "path": {"type": "Exact", "value": path}}])
        self.assertEqual(rule["backendRefs"][0]["name"], "infra-agentgateway-extauth-apikey-bridge-backend")
        traffic = resource(rendered, "AgentgatewayPolicy", "ws-key-refresh")["spec"]["traffic"]
        expression, = traffic["authorization"]["policy"]["matchExpressions"]
        headers = {"content-type": "application/json", "content-length": "65536", "host": "internal",
                   "accept": "*/*", "user-agent": "synthetic", "accept-encoding": "gzip"}
        request = {"method": "POST", "pathAndQuery": path, "headers": headers}
        peer = {"subjectCn": "monitor-agentgateway-extproc"}
        self.assertTrue(self.evaluate(expression, {"request": request, "source": peer}))
        for other in ({}, {"subjectCn": "other"}, {**peer, "connectHeaders": {"host": "other"}}):
            self.assertFalse(self.evaluate(expression, {"request": request, "source": other}))
        for extra in ({"authorization": "Bearer synthetic"}, {"cookie": "invalid"}, {"upgrade": "websocket"},
                      {"proxy-authorization": "invalid"}, {"content-length": "65537"}, {"content-type": "text/plain"}):
            self.assertFalse(self.evaluate(expression, {"request": dict(request, headers=headers | extra), "source": peer}))
        for bad in ({"pathAndQuery": path + "?target=other"}, {"method": "CONNECT"}, {"method": "GET"}):
            self.assertFalse(self.evaluate(expression, {"request": request | bad, "source": peer}))

    def test_websocket_routes_use_only_effective_model_credentials(self):
        values = binding_values()
        binding = values["external-api-providers"][0]
        binding.update(websocket=True, localReroute="local-chat")
        binding["models"][0]["credentialSources"] = ["global"]
        binding["models"].append({"name": "byok", "upstreamModel": "upstream-byok",
                                  "credentialSources": ["override"], "piiMode": "observe"})
        values["authKeycloak"]["agentgatewayClientRoles"].append("model:byok:invoke")
        rendered = render("agentgateway", values)

        def policy(result):
            data = resource(result, "ConfigMap", "monitor-agentgateway-extproc-websocket")["data"]["bindings.json"]
            self.assertNotIn("synthetic-credential", data)
            self.assertNotIn("example-openai-key", data)
            config = json.loads(data)
            self.assertEqual(config["policy_revision"], catalog(result)["policy_revision"])
            return config["bindings"]

        row = policy(rendered)["openai"]
        public = catalog(rendered)
        self.assertFalse(any("websocket" in profile for profile in public["profiles"]))
        revision = public["policy_revision"]
        self.assertEqual(row["credential_sources"], {"example-chat": ["global"], "byok": ["override"]})
        self.assertEqual(row["destination_policy"]["models"], {"example-chat": True, "byok": "observe"})
        self.assertEqual(row["reroute_targets"]["local-chat"]["binding_id"], "local")
        self.assertEqual(row["paths"], {"api:global": "/bindings/openai/v1/responses",
                                        "api:override": "/override/bindings/openai/v1/responses",
                                        "forward_proxy:override": "/v1/responses"})
        for mode, auth in [("global", {"secretRef": {"name": "example-openai-key"}}),
                           ("override", {"passthrough": {}})]:
            name = f"ws-out-openai-{mode}"
            route = resource(rendered, "HTTPRoute", name)["spec"]
            self.assertEqual(route["parentRefs"], [{"name": "infra-agentgateway-gateway", "sectionName": "ws-upstream"}])
            rule, = route["rules"]
            path = f"/ws/{revision}/openai/{mode}"
            self.assertEqual(rule["matches"], [{"method": "GET", "path": {"type": "Exact", "value": path}}])
            rewrite = rule["filters"][0]["urlRewrite"]
            self.assertEqual(rewrite["path"]["replaceFullPath"], "/v1/responses")
            backend = resource(rendered, "AgentgatewayBackend", rule["backendRefs"][0]["name"])["spec"]
            self.assertEqual(backend["static"]["host"], "provider.example.test")
            self.assertEqual(backend["policies"]["tls"]["sni"], rewrite["hostname"])
            self.assertEqual(backend["policies"]["auth"], auth)

        moved = copy.deepcopy(values)
        moved["external-api-providers"][0]["upstreamURL"] = "https://replacement.example.test/v1"
        changed = render("agentgateway", moved)
        new_path = f"/ws/{catalog(changed)['policy_revision']}/openai/override"
        old_path = f"/ws/{revision}/openai/override"
        self.assertNotEqual(old_path, new_path)
        name = "ws-out-openai-override"
        new_rule, = resource(changed, "HTTPRoute", name)["spec"]["rules"]
        self.assertEqual(new_rule["matches"], [{"method": "GET", "path": {"type": "Exact", "value": new_path}}])
        old_rule, = resource(rendered, "HTTPRoute", name)["spec"]["rules"]
        self.assertNotEqual(old_rule["backendRefs"], new_rule["backendRefs"])
        target = resource(changed, "AgentgatewayBackend", new_rule["backendRefs"][0]["name"])
        self.assertEqual(target["spec"]["static"]["host"], "replacement.example.test")
        for result, current, stale in [(rendered, old_path, new_path), (changed, new_path, old_path)]:
            traffic = resource(result, "AgentgatewayPolicy", name)["spec"]["traffic"]
            expression, = traffic["authorization"]["policy"]["matchExpressions"]
            for path in (current, stale):
                request = {"method": "GET", "path": path, "pathAndQuery": path, "headers": {
                    "upgrade": "websocket", "connection": "Upgrade", "sec-websocket-version": "13",
                    "sec-websocket-key": "a" * 22 + "==", "authorization": "Bearer synthetic"}}
                peer = {"subjectCn": "monitor-agentgateway-extproc"}
                self.assertEqual(self.evaluate(expression, {"request": request, "source": peer}), path == current)
                if path == current:
                    for other in ({}, {"subjectCn": "other"}, {**peer, "connectHeaders": {"host": "other"}}):
                        self.assertFalse(self.evaluate(expression, {"request": request, "source": other}))

        values["infraAgentgatewayWrapperSecrets"]["providerCredentials"].pop("example-openai-key")
        missing = render("agentgateway", values)
        row = policy(missing)["openai"]
        self.assertEqual(row["credential_sources"]["example-chat"], [])
        self.assertNotIn("api:global", row["paths"])
        self.assertNotIn("ws-out-openai-global", missing.stdout)
        binding["websocket"] = False
        disabled = render("agentgateway", values)
        self.assertEqual(policy(disabled), {})
        self.assertNotIn("ws-upstream", disabled.stdout)
        binding.update(websocket=True, profiles=["openai-chat-completions-v1"])
        self.assertIn("websocket requires", render("agentgateway", values, check=False).stderr)

    def test_profile_matches_on_enabled_entries_and_public_operation_fields(self):
        values = capacity_values(1)
        binding = values["external-api-providers"][0]
        chat, responses = "openai-chat-completions-v1", "openai-responses-v1"
        binding["profiles"] = [chat, responses]
        evidence = {"evidence_ref": "qualification-12", "verified_at": "2026-12-09T10:00:00Z"}
        with tempfile.TemporaryDirectory() as temp:
            chart = Path(temp) / "agentgateway"
            shutil.copytree(ROOT / "charts" / "agentgateway", chart)
            path = chart / "catalog/ai-profiles.yaml"
            profiles = yaml.safe_load(path.read_text())
            profiles[responses]["internal"] = True
            profiles[responses]["operations"][0].update(evidence, internal=True)
            for field, api, inspected, error in [
                ("proxyPath", True, False, None),
                ("proxyPath", True, True, "overlapping inspected POST matches"),
                ("path", False, True, None),
                ("path", True, True, "overlapping API POST matches"),
            ]:
                with self.subTest(field=field, api=api, inspected=inspected):
                    profile = profiles[responses]
                    profile.update(path="/v1/responses", proxyPath="/native/responses")
                    profile[field] = profiles[chat]["path"]
                    path.write_text(yaml.safe_dump(profiles))
                    values["aiGateway"]["proxy"]["enabled"] = inspected
                    binding["routes"]["api"]["enabled"] = api
                    binding["routes"]["inspected"]["enabled"] = inspected
                    result = render(chart, values, check=False)
                    if error:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(error, result.stderr)
                        continue
                    self.assertEqual(result.returncode, 0, result.stderr)
                    public = {row["id"]: row for row in catalog(result)["profiles"]}
                    self.assertNotIn("internal", public[responses])
                    operation, = public[responses]["operations"]
                    self.assertNotIn("internal", operation)
                    self.assertEqual({key: operation[key] for key in evidence}, evidence)
                    self.assertTrue(evidence.keys().isdisjoint(public[chat]["operations"][0]))

    def test_incompatible_profile_credential_headers_rejected_in_either_order(self):
        values = capacity_values(1)
        binding = values["external-api-providers"][0]
        chat, responses = "openai-chat-completions-v1", "openai-responses-v1"
        with tempfile.TemporaryDirectory() as temp:
            chart = Path(temp) / "agentgateway"
            shutil.copytree(ROOT / "charts/agentgateway", chart)
            path = chart / "catalog/ai-profiles.yaml"
            profiles = yaml.safe_load(path.read_text())
            profiles[responses]["credentialHeader"] = "x-api-key"
            path.write_text(yaml.safe_dump(profiles))
            for order in [[chat, responses], [responses, chat]]:
                with self.subTest(order=order):
                    binding["profiles"] = order
                    result = render(chart, values, check=False)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("profiles require different provider credential headers", result.stderr)

    def test_mcp_source_metadata_is_trusted_and_independent_of_pii_scanning(self):
        values = binding_values()
        values["mcp-servers"] = {
            "enabled": True, "studioSetup": {"enabled": True}, "approvedHosts": ["tools.example.test"],
            "contextforgeRoutesEnabled": ["context7"],
            "catalog": {
                "presets": {"context7": {"enabled": True, "piiMode": "disabled",
                                          "sourceClass": "MCP_TOOL_DOCS"}},
                "custom": [
                    {"name": "unmapped", "enabled": True, "host": "tools.example.test", "piiMode": "disabled"},
                    {"name": "mapped", "enabled": True, "host": "tools.example.test", "piiMode": "disabled",
                     "sourceClass": "MCP_TOOL_" + "A" * 55},
                ],
            },
        }
        expected = {"context7": "MCP_TOOL_DOCS", "unmapped": "MCP_TOOL_DEFAULT",
                    "mapped": "MCP_TOOL_" + "A" * 55}
        values["authKeycloak"]["agentgatewayClientRoles"].extend(f"mcp:{name}:invoke" for name in expected)
        rendered = render("agentgateway", values)
        for name, source_class in expected.items():
            with self.subTest(destination=name):
                processing = resource(rendered, "AgentgatewayPolicy", f"mcp-{name}-policy")["spec"]["traffic"]["extProc"]
                self.assertEqual(processing["failureMode"], "FailClosed")
                policy = CredentialModeTests.value(
                    processing["metadataContext"]["neurwerk.destination_policy"]["destination_policy"],
                    {"metadata": {"neurwerk_identity": {"principal_id": "synthetic-user", "account_email": None}},
                     "request": {"headers": {"source_class": "MCP_TOOL_FORGED"}}},
                )
                self.assertEqual(policy["source_class"], source_class)
                self.assertEqual(policy["destination_id"], name)
                self.assertIs(policy["pii_enabled"], False)

    def test_shipped_mcp_presets_have_identity_labels(self):
        values = binding_values()
        labels = {"glitchtip": "MCP_TOOL_GLITCHTIP", "context7": "MCP_TOOL_CONTEXT7",
                  "brave": "MCP_TOOL_BRAVE", "github": "MCP_TOOL_GITHUB"}
        presets = {name: {"enabled": True} for name in labels}
        presets["glitchtip"]["registration"] = {"upstream_url": "https://errors.example.test/mcp"}
        presets["github"]["registration"] = {"oauth": {
            "client_id": "synthetic-app", "redirect_uri": "https://studio.example.test/oauth/callback"}}
        values["mcp-servers"] = {"enabled": True, "studioSetup": {"enabled": True}, "contextforgeRoutesEnabled": list(labels),
                                 "catalog": {"presets": presets}}
        values["authKeycloak"]["agentgatewayClientRoles"].extend(f"mcp:{name}:invoke" for name in labels)
        rendered = render("agentgateway", values)
        for name, label in labels.items():
            processing = resource(rendered, "AgentgatewayPolicy", f"mcp-{name}-policy")["spec"]["traffic"]["extProc"]
            policy = CredentialModeTests.value(
                processing["metadataContext"]["neurwerk.destination_policy"]["destination_policy"],
                {"metadata": {"neurwerk_identity": {"principal_id": "synthetic-user", "account_email": None}}},
            )
            self.assertEqual(policy["source_class"], label)

    def test_mcp_source_class_rejects_invalid_preset_and_custom_values(self):
        for source_class in (None, "", "MCP_TOOL_", "MCP_TOOL_lower", "MCP_TOOL_A-B",
                             "MCP_TOOL_A\n", "MCP_TOOL_" + "A" * 56, 7):
            for kind in ("presets", "custom"):
                with self.subTest(source_class=source_class, kind=kind):
                    entry = {"enabled": True, "sourceClass": source_class}
                    catalog = {"presets": {"context7": entry}} if kind == "presets" else {
                        "custom": [{"name": "synthetic", "host": "tools.example.test", **entry}]}
                    result = render("agentgateway", {"mcp-servers": {"studioSetup": {"enabled": True}, "catalog": catalog}}, check=False)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("sourceClass", result.stderr)

    def test_model_modes_limit_catalog_and_native_targets(self):
        values = binding_values()
        binding = values["external-api-providers"][0]
        binding["models"] = [
            {"name": "global-chat", "upstreamModel": "global-upstream", "credentialSources": ["global"]},
            {"name": "override-chat", "upstreamModel": "override-upstream", "credentialSources": ["override"]},
        ]
        values["authKeycloak"]["agentgatewayClientRoles"].extend(
            ["model:global-chat:invoke", "model:override-chat:invoke"])
        rendered = render("agentgateway", values)
        owner = next(entry for entry in catalog(rendered)["external-api-providers"] if entry["id"] == "openai")
        for model, allowed in [("global-chat", "global"), ("override-chat", "override")]:
            destination = next(item for item in owner["destinations"] if item["id"] == model)
            self.assertEqual([mode["source"] for mode in destination["credential_modes"]], [allowed])
            virtual = next(doc for doc in documents(rendered) if doc["kind"] == "AgentgatewayModel"
                           and "virtualModel" in doc["spec"] and doc["spec"]["match"]["model"] == model)
            targets = virtual["spec"]["virtualModel"]["conditional"]["targets"]
            for source in ["global", "override"]:
                context = {"metadata": {"neurwerk_admission": {"provider_credential_source": source}},
                           "extproc": {"neurwerk.request_context": {
                               "dispatch_destination_id": model, "dispatch_binding_id": "openai"}}}
                self.assertEqual(any(CredentialModeTests.value(target["when"], context) for target in targets),
                                 source == allowed)
        binding["routes"]["api"]["enabled"] = False
        invalid = render("agentgateway", values, check=False)
        self.assertIn("inspected-only models require override", invalid.stderr)
        binding["routes"]["api"]["enabled"] = True
        binding["models"][0]["credentialSources"] = ["none"]
        self.assertNotEqual(render("agentgateway", values, check=False).returncode, 0)

    def test_studio_cors_is_exact_and_attached_to_every_external_route(self):
        values = capacity_values(65)
        values["frontendStudio"] = {"studio": {"hostname": "studio.example.test"}}
        rendered = render("agentgateway", values)
        middleware = resource(rendered, "Middleware", "infra-agentgateway-studio-cors")
        headers = middleware["spec"]["headers"]
        self.assertEqual(headers["accessControlAllowOriginList"], ["https://studio.example.test"])
        self.assertIs(headers["accessControlAllowCredentials"], False)
        self.assertEqual(headers["accessControlAllowMethods"], ["GET", "POST", "DELETE", "OPTIONS"])
        self.assertIn("Authorization-Neurwerk", headers["accessControlAllowHeaders"])
        self.assertNotIn("X-Neurwerk-Credential-Mode", headers["accessControlAllowHeaders"])
        self.assertIn("Mcp-Protocol-Version", headers["accessControlAllowHeaders"])
        self.assertNotIn("*", headers["accessControlAllowHeaders"])
        route = resource(rendered, "HTTPRoute", "infra-agentgateway-external-httproute")
        self.assertGreater(len(route["spec"]["rules"]), 1)
        for rule in route["spec"]["rules"]:
            self.assertEqual(rule["filters"], [{"type": "ExtensionRef", "extensionRef": {
                "group": "traefik.io", "kind": "Middleware", "name": "infra-agentgateway-studio-cors",
            }}])
            self.assertEqual(rule["backendRefs"][0]["name"], "infra-agentgateway-gateway")
        for hostname in ("place.holder", ""):
            values["frontendStudio"]["studio"]["hostname"] = hostname
            without_cors = render("agentgateway", values)
            self.assertFalse(any(doc["kind"] == "Middleware" and doc["metadata"]["name"] == "infra-agentgateway-studio-cors"
                                 for doc in documents(without_cors)))
            self.assertTrue(all("filters" not in rule for rule in resource(
                without_cors, "HTTPRoute", "infra-agentgateway-external-httproute"
            )["spec"]["rules"]))

    def test_legacy_inputs_are_rejected_even_when_empty(self):
        for key, value in [("bindings", []), ("localModelDiscovery", {})]:
            values = binding_values()
            values["aiGateway"][key] = value
            self.assertNotEqual(render("agentgateway", values, check=False).returncode, 0)
        self.assertNotEqual(render("agentgateway", {"mcp": {}}, check=False).returncode, 0)
        for key in ["api", "apiPath", "inspect", "local"]:
            values = binding_values()
            values["external-api-providers"][0][key] = ""
            self.assertNotEqual(render("agentgateway", values, check=False).returncode, 0)

    def test_ownership_and_references_are_unambiguous(self):
        values = binding_values()
        original = values["external-api-providers"][0]
        for override in [
            {"id": original["id"]},
            {"upstreamURL": original["upstreamURL"]},
            {"upstreamURL": "https://provider.example.test:443/v1/"},
            {"models": original["models"]},
            {"routes": {
                "api": {"enabled": True, "path": "/overlap/nested"}, "inspected": {"enabled": False}}},
        ]:
            candidate = copy.deepcopy(values)
            candidate["external-api-providers"][0]["routes"]["api"]["path"] = "/overlap"
            duplicate = copy.deepcopy(original)
            duplicate.update(id="another-owner", upstreamURL="https://other.example.test/v1",
                             routes={"api": {"enabled": True, "path": "/other/api"}, "inspected": {"enabled": False}},
                             models=[{"name": "other-chat", "upstreamModel": "other-upstream"}])
            candidate["authKeycloak"]["agentgatewayClientRoles"].append("model:other-chat:invoke")
            duplicate.update(override)
            candidate["external-api-providers"].append(duplicate)
            self.assertNotEqual(render("agentgateway", candidate, check=False).returncode, 0)
        result = catalog(render("agentgateway", values))
        self.assertEqual(set(result), {"schema_version", "catalog_revision", "policy_revision", "profiles",
                                      *PROVIDER_GROUPS, "mcp-servers"})
        all_ids = set()
        destinations = set()
        routes = {}
        profiles = {profile["id"] for profile in result["profiles"]}
        for owner in catalog_owners(result):
            fields = {"id", "provider_id", "display_name", "routes", "destinations"}
            if owner["destinations"][0]["kind"] == "model":
                fields.add("global_credential_status")
            self.assertEqual(set(owner), fields)
            self.assertNotIn(owner["id"], all_ids)
            all_ids.add(owner["id"])
            local = {route["id"] for route in owner["routes"]}
            for route in owner["routes"]:
                if route["entry_mode"] == "api":
                    self.assertEqual(route["identity_header"], "Authorization-Neurwerk" if route["provider_credential_source"] == "override" else "Authorization")
                else:
                    self.assertNotIn("credential_mode_header", route)
                if route["id"] in routes:
                    self.assertEqual(route["id"], "forward-proxy")
                    self.assertEqual(routes[route["id"]], route)
                routes[route["id"]] = route
            for destination in owner["destinations"]:
                key = (destination["kind"], destination["id"])
                self.assertNotIn(key, destinations)
                destinations.add(key)
                self.assertEqual(destination["provider_id"], owner["provider_id"])
                self.assertLessEqual(set(destination["endpoint_ids"]), local)
                self.assertLessEqual(set(destination["profile_ids"]), profiles)
                self.assertEqual(len(destination["endpoint_ids"]), len(set(destination["endpoint_ids"])))
                self.assertEqual(len(destination["profile_ids"]), len(set(destination["profile_ids"])))

    def test_duplicate_modes_and_profiles_are_rejected(self):
        for field, duplicate in [("credentialSources", "global"), ("profiles", "openai-responses-v1")]:
            values = binding_values()
            values["external-api-providers"][0][field] = [duplicate, duplicate]
            self.assertNotEqual(render("agentgateway", values, check=False).returncode, 0)
        for sources in [[], ["unknown"], ["global", "global"], ["override", "override"],
                        ["global", "company"], ["override", "caller_supplied"],
                        ["global", "none"], ["override", "none"]]:
            with self.subTest(sources=sources):
                values = binding_values()
                values["external-api-providers"][0]["credentialSources"] = sources
                self.assertNotEqual(render("agentgateway", values, check=False).returncode, 0)

    def test_legacy_credential_sources_are_rejected(self):
        for canonical, aliases in [
            (["global"], ["company"]),
            (["override"], ["caller_supplied"]),
            (["override", "global"], ["caller_supplied", "company"]),
            (["override", "global"], ["override", "company"]),
            (["global", "override"], ["global", "caller_supplied"]),
        ]:
            with self.subTest(aliases=aliases):
                values = binding_values()
                provider = values["external-api-providers"][0]
                provider["credentialSources"] = canonical
                if "global" in canonical:
                    provider["localReroute"] = "local-chat"
                else:
                    provider.pop("authSecret")
                render("agentgateway", values)
                provider["credentialSources"] = aliases
                self.assertNotEqual(render("agentgateway", values, check=False).returncode, 0)

    def test_provisioning_and_frozen_caller_choice(self):
        revisions = {}
        for credential in [None, "", "synthetic-provider-token", "rotated-provider-token"]:
            values = binding_values()
            inputs = values["infraAgentgatewayWrapperSecrets"]["providerCredentials"]
            if credential is None:
                inputs.pop("example-openai-key")
            else:
                inputs["example-openai-key"] = credential
            rendered = render("agentgateway", values)
            result = catalog(rendered)
            owner = next(entry for entry in result["external-api-providers"] if entry["id"] == "openai")
            self.assertEqual(owner["global_credential_status"], "configured" if credential else "missing")
            self.assertEqual(result["self-hosted-api-providers"][0]["global_credential_status"], "disabled")
            self.assertNotIn("company_credential_status", json.dumps(result))
            if credential:
                self.assertNotIn(credential, json.dumps(result))
            revisions[credential] = (result["catalog_revision"], result["policy_revision"])
            modes = {mode["source"] for mode in owner["destinations"][0]["credential_modes"]}
            self.assertEqual("global" in modes, bool(credential))
            self.assertIn("override", modes)
            processing = resource(rendered, "AgentgatewayPolicy", "ai-openai-api-processing")["spec"]["traffic"]
            expression = processing["extProc"]["conditional"][0]["policy"]["metadataContext"]["neurwerk.destination_policy"]["request_context"]
            self.assertIn('metadata.neurwerk_identity.provider_credential_source', expression)
            # Empty/malformed values still count as supplied; no response or token
            # validity can cause global selection. extProc validates their syntax.
            self.assertNotIn("request.headers", expression)
            self.assertNotIn("response", expression)
            route = processing["authorization"]["policy"]["matchExpressions"][0]
            self.assertIn('["override","global"]' if credential else '["override"]', route)
            identity = {
                "contract_version": 1, "request_id": "request", "principal_id": "user",
                "credential_context_version": "1", "credential_id": "key", "credential_kind": "personal",
                "entry_mode": "api", "policy_revision": catalog(rendered)["policy_revision"],
                "path": "/bindings/openai/v1/chat/completions", "method": "POST", "standard_oidc": False,
                "permissions": ["llm:invoke", "model:example-chat:invoke", "provider:openai:global-use"],
            }
            env = Environment()
            program = env.program(env.compile(expression))
            for headers, counts, admitted in [
                ([], {}, bool(credential)),
                (["authorization"], {"authorization": 1}, True),
                (["authorization"], {"authorization": 2}, False),
                (["authorization", "x-api-key"], {"authorization": 1, "x-api-key": 1}, False),
                (["x-api-key"], {"x-api-key": 1}, False),
            ]:
                identity.update(provider_headers=headers, provider_header_counts=counts,
                                provider_credential_source="override" if headers else "global")
                selected_route = route
                if headers:
                    selected_route = resource(rendered, "AgentgatewayPolicy", "ai-openai-api-override-processing")["spec"]["traffic"]["authorization"]["policy"]["matchExpressions"][0]
                identity["path"] = ("/override" if headers else "") + "/bindings/openai/v1/chat/completions"
                context = {"jwt": {}, "metadata": {"neurwerk_identity": identity}}
                self.assertEqual(self.evaluate(selected_route, context), admitted)
                frozen = program.evaluate({"metadata": json_to_cel(context["metadata"])})
                if "authorization" in headers:
                    self.assertEqual(frozen["provider_credential_source"], "override")
            identity.update(provider_headers=[], provider_header_counts={}, permissions=["llm:invoke"])
            self.assertFalse(self.evaluate(route, {"jwt": {}, "metadata": {"neurwerk_identity": identity}}))
        self.assertEqual(revisions[None], revisions[""])
        self.assertEqual(revisions["synthetic-provider-token"], revisions["rotated-provider-token"])
        self.assertNotEqual(revisions[None][0], revisions["synthetic-provider-token"][0])
        for credential in [" ", "token with space", " token", "token\n", {}, [], 12, '{"key":"value"}']:
            values = binding_values()
            values["infraAgentgatewayWrapperSecrets"]["providerCredentials"]["example-openai-key"] = credential
            self.assertNotEqual(render("agentgateway", values, check=False).returncode, 0)
        values = binding_values()
        values["external-api-providers"][0]["credentialSources"] = ["global"]
        values["infraAgentgatewayWrapperSecrets"]["providerCredentials"]["example-openai-key"] = ""
        result = catalog(render("agentgateway", values))
        owner = next(owner for owner in result["external-api-providers"] if owner["id"] == "openai")
        self.assertEqual(owner["global_credential_status"], "missing")
        self.assertEqual(owner["destinations"][0]["endpoint_ids"], ["api-openai"])
        self.assertEqual(owner["destinations"][0]["credential_modes"], [])
        values["external-api-providers"][0]["credentialSources"] = ["override"]
        values["external-api-providers"][0].pop("authSecret")
        values["mcp-servers"] = {"enabled": True, "studioSetup": {"enabled": True}, "contextforgeRoutesEnabled": ["context7"],
                                 "catalog": {"presets": {"context7": {"enabled": True}}}}
        values["authKeycloak"]["agentgatewayClientRoles"].append("mcp:context7:invoke")
        result = catalog(render("agentgateway", values))
        owner = next(owner for owner in result["external-api-providers"] if owner["id"] == "openai")
        self.assertEqual(owner["global_credential_status"], "disabled")
        self.assertEqual([mode["source"] for mode in owner["destinations"][0]["credential_modes"]],
                         ["override"])
        self.assertTrue(result["mcp-servers"])
        for owner in result["mcp-servers"]:
            self.assertNotIn("global_credential_status", owner)

    def test_group_classification_does_not_change_backend_auth(self):
        values = binding_values()
        provider = values["external-api-providers"].pop(0)
        values["self-hosted-api-providers"].append(provider)
        rendered = render("agentgateway", values)
        owner = next(entry for entry in catalog(rendered)["self-hosted-api-providers"] if entry["id"] == "openai")
        self.assertEqual({mode["source"] for mode in owner["destinations"][0]["credential_modes"]},
                         {"global", "override"})
        global_mode = next(doc for doc in documents(rendered) if doc["kind"] == "AgentgatewayModel"
                       and doc["metadata"]["name"].startswith("ai-openai-") and doc["metadata"]["name"].endswith("-global"))
        self.assertEqual(global_mode["spec"]["policies"]["auth"]["secretRef"], {"name": "example-openai-key"})

    def test_discovery_scope_and_bridge_inputs(self):
        values = binding_values()
        values["self-hosted-api-providers"][0]["routes"]["api"]["path"] = "/self-hosted/api"
        values["aiGateway"]["selfHosted"] = {
            "enabled": True, "chatBindingId": "local",
            "transcription": {"enabled": True, "upstreamURL": "https://whisper.example.test",
                              "upstreamModel": "runtime/whisper"},
            "document": {"enabled": True},
        }
        values["docling"] = {"enabled": True}
        values["authKeycloak"]["agentgatewayClientRoles"] += [
            "model:self-hosted/stt-general:invoke", "model:self-hosted/docling-standard:invoke",
        ]
        values["external-api-providers"][1]["enabled"] = False
        codex = {
            "id": "codex", "enabled": True, "providerId": "openai",
            "upstreamURL": "https://chatgpt.com/backend-api/codex",
            "credentialSources": ["override"], "profiles": ["openai-codex-responses-v1"],
            "routes": {"api": {"enabled": True}, "inspected": {"enabled": False}},
            "models": [{"name": "codex-chat", "upstreamModel": "codex-upstream"}],
        }
        values["external-subscription-providers"] = [codex]
        values["authKeycloak"]["agentgatewayClientRoles"].append("model:codex-chat:invoke")
        values["aiGateway"]["approvedOidcClients"] = [
            {"clientId": "addon-one", "bindings": ["openai"]},
            {"clientId": "addon-two", "bindings": ["local", "self-hosted"]},
            {"clientId": "addon-three", "bindings": ["codex"]},
        ]
        rendered = render("agentgateway", values)
        self.assertNotIn("/local/api", rendered.stdout)
        self.assertNotIn("ai-local-model-discovery", rendered.stdout)
        old_mount = copy.deepcopy(values)
        old_mount["self-hosted-api-providers"][0]["routes"]["api"]["path"] = "/local/api"
        rejected = render("agentgateway", old_mount, check=False)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("must set routes.api.path to /self-hosted/api or omit it", rejected.stderr)
        for binding, prefix in [("openai", "/bindings/openai"),
                                 ("self-hosted", "/self-hosted/api"),
                                 ("codex", "/bindings/codex")]:
            route = resource(rendered, "HTTPRoute", f"ai-{binding}-model-discovery")
            first, second = route["spec"]["rules"]
            self.assertEqual(first["matches"][0]["path"]["value"], prefix + "/v1/models")
            self.assertEqual(first["filters"][0]["urlRewrite"]["path"]["replaceFullPath"],
                             f"/gateway/model-discovery/api-{binding}/models")
            self.assertEqual(second["filters"][0]["urlRewrite"]["path"]["replacePrefixMatch"],
                             f"/gateway/model-discovery/api-{binding}/models")
            expression = resource(rendered, "AgentgatewayPolicy", f"ai-{binding}-model-discovery-processing")["spec"]["traffic"]["authorization"]["policy"]["matchExpressions"][0]
            self.assertIn(prefix + "/v1/models/", expression)
            self.assertIn('metadata.neurwerk_identity.method == "GET"', expression)
            self.assertNotIn("model:model/", expression)
        owners = {item["id"]: item for item in catalog(rendered)["self-hosted-api-providers"]}
        self.assertEqual([item["id"] for item in owners["local"]["destinations"]], ["local-chat"])
        self.assertEqual(owners["local"]["routes"][0]["id"], "api-local")
        self.assertTrue(owners["local"]["routes"][0]["url"].endswith("/self-hosted/api/v1/chat/completions"))
        self.assertEqual(owners["local"]["destinations"][0]["endpoint_ids"], ["api-local"])
        self.assertEqual(owners["self-hosted"]["destinations"], [])
        self.assertEqual(owners["self-hosted"]["routes"][0]["id"], "api-self-hosted")
        self.assertTrue(owners["self-hosted"]["routes"][0]["url"].endswith("/self-hosted/api/v1"))
        self.assertEqual(owners["self-hosted"]["routes"][0]["projection_destination_ids"],
                         ["local-chat", "self-hosted/docling-standard", "self-hosted/stt-general"])
        self.assertEqual(len({route["url"] for entry in owners.values() for route in entry["routes"]}), 4)
        self.assertEqual([item["id"] for item in owners["whisper"]["destinations"]],
                         ["self-hosted/stt-general"])
        backend = resource(rendered, "AgentgatewayBackend", "ai-native-whisper")
        self.assertEqual(backend["spec"]["policies"]["transformation"], {
            "request": {"remove": ["x-neurwerk-native-admission"]},
            "response": {"remove": ["x-neurwerk-native-admission"]},
        })
        published = resource(rendered, "ConfigMap", "agentgateway-access-catalog")
        self.assertNotIn("model:self-hosted/stt-general:invoke", published["data"]["values.yaml"])
        bridge = render("keycloak-api-key-bridge", values)
        mapping = json.loads(env_value(bridge, "KEYCLOAK_API_KEY_BRIDGE_GATEWAY_CALLER_OIDC_CLIENTS_BY_BINDING"))
        self.assertEqual(mapping, {"openai": ["addon-one"], "openrouter": [],
                                   "self-hosted": ["addon-two"],
                                   "codex": ["addon-three"]})
        env = resource(bridge, "Deployment", "auth-keycloak-api-key-bridge-deployment")["spec"]["template"]["spec"]["containers"][0]["env"]
        self.assertFalse(any(item["name"] in {
            "KEYCLOAK_API_KEY_BRIDGE_GATEWAY_CALLER_OIDC_BINDINGS",
            "KEYCLOAK_API_KEY_BRIDGE_GATEWAY_DISCOVERY_BINDINGS",
        } for item in env))
        for enabled, api_enabled in [(False, True), (True, False)]:
            with self.subTest(enabled=enabled, api_enabled=api_enabled):
                codex["enabled"] = enabled
                codex["routes"]["api"]["enabled"] = api_enabled
                bridge = render("keycloak-api-key-bridge", values)
                mapping = json.loads(env_value(
                    bridge, "KEYCLOAK_API_KEY_BRIDGE_GATEWAY_CALLER_OIDC_CLIENTS_BY_BINDING"))
                self.assertEqual(mapping, {"openai": ["addon-one"],
                                           "openrouter": [], "self-hosted": ["addon-two"]})

        codex["enabled"] = codex["routes"]["api"]["enabled"] = True
        cases = [
            ("tts-german", "audio-speech", "/audio/speech", "/v1/audio/speech"),
            ("tts-german", "audio-voices", "/audio/voices", "/v1/audio/voices"),
            ("vad-general", "audio-speech-timestamps", "/audio/speech/timestamps", "/v1/audio/speech/timestamps"),
            ("diarization-general", "audio-diarization-stream", "/audio/diarization/stream", "/v1/diarization/stream"),
            ("ner-german-predict", "ner-predict", "/models/ner-german:predict", "/v1/models/ner-german:predict"),
            ("ner-english-predict", "ner-predict", "/models/ner-english:predict", "/v1/models/ner-english:predict"),
            ("ner-german-extract", "ner-extract", "/models/ner-german:extract", "/extract"),
            ("ner-english-extract", "ner-extract", "/models/ner-english:extract", "/extract"),
            ("ner-multilingual-extract", "ner-extract", "/models/ner-multilingual:extract", "/extract"),
        ]
        runtimes = {}
        for ident, _, _, _ in cases:
            runtimes.setdefault(ident, {"upstreamURL": f"https://{ident}.example.test",
                                        "address": f"10.0.0.{len(runtimes) + 1}"})
        runtimes["tts-german"].update(recipe="kokoro", upstreamModel="tts-german")
        runtimes["diarization-general"].update(
            principalId="12345678-0000-0000-0000-000000000001",
            runtimeSecretRef={"name": "diarization-test", "key": "api-key"},
        )
        values["aiGateway"]["selfHosted"]["runtimes"] = runtimes
        models = {
            "llm-general": "http://10.0.0.20:8080/v1",
            "vlm-general": "https://vlm-general.example.test/v1",
            "vlm-documents": "https://vlm-documents.example.test:8443/api/v1/",
            "vlm-images": "https://vlm-images.example.test",
        }
        binding = values["self-hosted-api-providers"][0]
        binding["models"] += [{"name": ident, "upstreamModel": f"runtime/{ident}", "upstreamURL": url}
                              for ident, url in models.items()]
        native_ids = {f"self-hosted/{ident.removesuffix('-extract').removesuffix('-predict')}"
                      for ident in runtimes}
        values["authKeycloak"]["agentgatewayClientRoles"] += [
            f"model:{ident}:invoke" for ident in sorted(native_ids | set(models))
        ]
        rendered = render("agentgateway", values)
        owners = {item["id"]: item for item in catalog(rendered)["self-hosted-api-providers"]}
        self.assertEqual(set(owners["self-hosted"]["routes"][0]["projection_destination_ids"]),
                         native_ids | set(models) | {"local-chat", "self-hosted/stt-general",
                                                   "self-hosted/docling-standard"})
        self.assertEqual(owners["ner-german"]["destinations"][0]["endpoint_ids"],
                         ["api-ner-german-extract", "api-ner-german-predict"])
        self.assertEqual(len(owners["ner-german"]["destinations"]), 1)
        bases = {item["spec"]["baseURL"] for item in documents(rendered)
                 if item["kind"] == "AgentgatewayModel" and item["spec"].get("visibility") == "Internal"
                 and any(ref["name"] == "ai-local-api" for ref in item["spec"]["parentRefs"])}
        self.assertTrue(set(models.values()) <= bases)
        for override, error in [
            ({"upstreamURL": "https://127.0.0.1/v1"}, "approved DNS host or an explicit private local address"),
            ({"upstreamURL": "https://model.example.test/v1?token=synthetic"}, "without credentials, query or fragment"),
            ({"upstreamURL": "http://10.0.0.20/v1", "runtimeSecretRef": {"name": "example-model", "key": "api-key"}},
             "runtimeSecretRef requires exactly name and key and verified HTTPS"),
        ]:
            with self.subTest(model_override=override):
                invalid = copy.deepcopy(values)
                invalid["self-hosted-api-providers"][0]["models"][-1].update(override)
                rejected = render("agentgateway", invalid, check=False)
                self.assertNotEqual(rejected.returncode, 0)
                self.assertIn(error, rejected.stderr)
        for ident, operation, path, upstream in cases:
            with self.subTest(operation=operation, destination=ident):
                name = f"ai-native-{ident}"
                rule = next(rule for rule in resource(rendered, "HTTPRoute", name)["spec"]["rules"]
                            if rule["name"] == operation)
                self.assertEqual(rule["matches"], [{
                    "method": "GET" if operation in {"audio-voices", "audio-diarization-stream"} else "POST",
                    "path": {"type": "Exact", "value": "/self-hosted/api/v1" + path},
                }])
                self.assertEqual(rule["filters"][0]["urlRewrite"]["path"]["replaceFullPath"], upstream)
                backend = resource(rendered, "AgentgatewayBackend", name)["spec"]
                self.assertEqual(backend["static"]["host"], runtimes[ident]["address"])
                self.assertEqual(backend["policies"]["tls"]["verifySubjectAltNames"],
                                 [f"{ident}.example.test"])
                self.assertEqual("auth" in backend["policies"], ident == "diarization-general")
        for ident in ("tts-german", "ner-multilingual-extract"):
            lan_values = copy.deepcopy(values)
            runtime = lan_values["aiGateway"]["selfHosted"]["runtimes"][ident]
            runtime.update(upstreamURL="http://172.20.2.7:8080", address="172.20.2.7", allowHttp=True,
                           runtimeSecretRef={"name": "worker-key", "key": "api-key"})
            lan = render("agentgateway", lan_values)
            backend = resource(lan, "AgentgatewayBackend", f"ai-native-{ident}")["spec"]
            self.assertEqual(backend["static"], {"host": "172.20.2.7", "port": 8080})
            self.assertNotIn("tls", backend["policies"])
            self.assertEqual(backend["policies"]["auth"], {"secretRef": runtime["runtimeSecretRef"]})
            self.assertIn("location", backend["policies"]["transformation"]["response"]["remove"])
        for ident, override in [
            ("tts-german", {"recipe": "chatterbox"}),
            ("ner-english-extract", {}),
            ("vad-general", {}),
            ("diarization-general", {}),
            ("ner-multilingual-extract", {"allowHttp": False}),
            ("ner-multilingual-extract", {"caConfigMap": "runtime-ca"}),
            ("ner-multilingual-extract", {"address": "10.0.0.8"}),
            ("ner-multilingual-extract", {"upstreamURL": "http://172.32.0.7", "address": "172.32.0.7"}),
        ]:
            with self.subTest(lan_bearer_binding=ident, override=override):
                invalid = copy.deepcopy(values)
                runtime = invalid["aiGateway"]["selfHosted"]["runtimes"][ident]
                runtime.update(upstreamURL="http://10.0.0.7", address="10.0.0.7", allowHttp=True,
                               runtimeSecretRef={"name": "worker-key", "key": "api-key"})
                runtime.update(override)
                self.assertNotEqual(render("agentgateway", invalid, check=False).returncode, 0)
        ws = resource(rendered, "AgentgatewayPolicy", "ai-native-diarization-general-processing")["spec"]["traffic"]
        self.assertEqual(ws["extProc"]["conditional"][0]["policy"]["processingOptions"]["requestBodyMode"], "None")
        self.assertIn('credential_kind == "managed"', ws["authorization"]["policy"]["matchExpressions"][0])
        published = resource(rendered, "ConfigMap", "agentgateway-access-catalog")
        for ident in native_ids:
            self.assertNotIn(f"model:{ident}:invoke", published["data"]["values.yaml"])

        diarization = runtimes["diarization-general"]
        managed_id = diarization["principalId"]
        user_id = "12345678-0000-0000-0000-000000000002"
        grant = "model:self-hosted/diarization-general:invoke"
        path = "/self-hosted/api/v1/audio/diarization/stream"
        request = {"method": "GET", "path": path, "pathAndQuery": path, "headers": {
            "connection": "Upgrade", "upgrade": "websocket", "sec-websocket-version": "13",
            "sec-websocket-key": "dGhlIHNhbXBsZSBub25jZQ==",
        }}
        jwt = {"sub": user_id, "sid": user_id, "azp": "agentgateway", "typ": "Bearer",
               "resource_access": {"agentgateway": {"roles": ["llm:invoke", grant]}}}
        for owner_aware, managed, private_ws in [
            (False, True, False), (True, True, False), (True, False, False), (True, False, True),
        ]:
            if owner_aware:
                diarization.pop("runtimeSecretRef", None)
                diarization.update(sessionOwnership="gateway-principal",
                                   gatewayRuntimeSecretRef={"name": "diarization-gateway", "key": "api-key"})
            if not managed:
                diarization.pop("principalId", None)
            if private_ws:
                diarization.update(upstreamURL="http://10.0.0.7:8010", address="10.0.0.7", allowHttp=True)
                for override in [
                    {"allowHttp": False}, {"address": "10.0.0.8"}, {"caConfigMap": "runtime-ca"},
                    {"upstreamURL": "http://10.0.0.7:8000"},
                    {"upstreamURL": "http://172.32.0.7:8010", "address": "172.32.0.7"},
                    {"runtimeSecretRef": {"name": "direct", "key": "api-key"}},
                ]:
                    invalid = copy.deepcopy(values)
                    invalid["aiGateway"]["selfHosted"]["runtimes"]["diarization-general"].update(override)
                    self.assertNotEqual(render("agentgateway", invalid, check=False).returncode, 0, override)
            rendered = render("agentgateway", values)
            route = resource(rendered, "HTTPRoute", "ai-native-diarization-general")["spec"]["rules"][0]
            upstream = "/v1/diarization/gateway/stream" if owner_aware else "/v1/diarization/stream"
            self.assertEqual(route["filters"][0]["urlRewrite"]["path"]["replaceFullPath"], upstream)
            backend = resource(rendered, "AgentgatewayBackend", "ai-native-diarization-general")["spec"]["policies"]
            self.assertEqual("tls" in backend, not private_ws)
            self.assertEqual("location" in backend["transformation"]["response"]["remove"], private_ws)
            headers = backend["transformation"]["request"]
            if owner_aware:
                self.assertEqual(backend["auth"]["secretRef"], diarization["gatewayRuntimeSecretRef"])
                self.assertEqual(headers["set"], [{"name": "x-neurwerk-diarization-owner",
                                                   "value": "metadata.neurwerk_identity.principal_id"}])
            else:
                self.assertIn("x-neurwerk-diarization-owner", headers["remove"])
                self.assertNotIn("set", headers)
            catalog_data = catalog(rendered)
            entry = next(item for item in catalog_data["self-hosted-api-providers"]
                         if item["id"] == "diarization-general")
            self.assertEqual(entry["routes"][0]["caller_auth_modes"],
                             ["neurwerk_bearer", "oidc_bearer"] if owner_aware else ["neurwerk_bearer"])
            profile = next(p for p in catalog_data["profiles"] if p["id"] == "nemotron-diarization-stream-v1")
            self.assertTrue(any("GET wss://" in text and path in text for text in profile["limitations"]))
            traffic = resource(rendered, "AgentgatewayPolicy", "ai-admission-api-bindings")["spec"]["traffic"]
            expression, = traffic["authorization"]["policy"]["matchExpressions"]
            for claims, kind, principal, permissions, allowed in [
                (jwt, "", "", [], owner_aware),
                ({**jwt, "sid": "Ab_cd-Ef0123456789ABCDEF"}, "", "", [], owner_aware),
                ({**jwt, "sid": ""}, "", "", [], False),
                ({**jwt, "sid": "Ab/cd-Ef0123456789ABCDEF"}, "", "", [], False),
                ({**jwt, "sid": "Ab_cd-Ef0123456789ABCDE"}, "", "", [], False),
                ({**jwt, "sid": "Ab_cd-Ef0123456789ABCDEF",
                  "resource_access": {"agentgateway": {"roles": ["llm:invoke"]}}}, "", "", [], False),
                ({**jwt, "client_id": "service"}, "", "", [], False),
                ({**jwt, "preferred_username": "service-account-app"}, "", "", [], False),
                ({key: value for key, value in jwt.items() if key != "sid"}, "", "", [], False),
                ({}, "personal", user_id, ["llm:invoke", grant], owner_aware),
                ({}, "personal", "invalid-owner", ["llm:invoke", grant], False),
                ({}, "personal", user_id, ["llm:invoke"], False),
                ({}, "managed", managed_id, ["llm:invoke", grant], managed),
                ({}, "managed", user_id, ["llm:invoke", grant], False),
            ]:
                with self.subTest(owner_aware=owner_aware, managed=managed, claims=claims, kind=kind):
                    context = {"jwt": claims, "request": request, "extauthz": {
                        "contract_version": 1, "principal_id": principal, "credential_id": "synthetic",
                        "credential_kind": kind, "permissions": permissions,
                    }}
                    self.assertEqual(CredentialModeTests.value(expression, context), allowed)

        for docling, budget_mib, transport_bytes in [(False, 52, 52 * 1024**2 + 65536), (True, 56, 68222976)]:
            with self.subTest(docling=docling):
                processor = render("agentgateway-extproc", {
                    "docling": {"enabled": docling},
                    "aiGateway": {"selfHosted": {
                        "enabled": True, "transcription": {"enabled": True},
                        "document": {"enabled": docling},
                    }},
                })
                self.assertEqual(env_value(processor, "EXTPROC_NATIVE__MAX_REQUEST_BYTES"),
                                 str(budget_mib * 1024**2))
                self.assertEqual(env_value(processor, "EXTPROC_NATIVE__WHISPER_MAX_REQUEST_BYTES"), str(26 * 1024**2))
                self.assertEqual(env_value(processor, "EXTPROC_GRPC_MAX_RECEIVE_MESSAGE_BYTES"), str(transport_bytes))

    def test_capacity_and_constant_shared_policy(self):
        for count in [9, 33, 256]:
            rendered = render("agentgateway", capacity_values(count))
            result = catalog(rendered)
            ids = {route["id"] for owner in catalog_owners(result) for route in owner["routes"]}
            self.assertEqual(len(ids), count)
            edge = resource(rendered, "HTTPRoute", "infra-agentgateway-external-httproute")["spec"]
            self.assertLessEqual(len(edge["rules"]), 16)
            self.assertTrue(all(len(rule["matches"]) <= 64 for rule in edge["rules"]))
            self.assertEqual(sum(len(rule["matches"]) for rule in edge["rules"]), count)
            traffic = resource(rendered, "AgentgatewayPolicy", "ai-admission-api-bindings")["spec"]["traffic"]
            self.assertLessEqual(len(traffic["transformation"]["conditional"]), 16)
            for branch in traffic["transformation"]["conditional"]:
                self.assertLessEqual(len(branch["condition"]), 16384)
                for direction in ["request", "response"]:
                    for action in ["add", "set", "remove"]:
                        self.assertLessEqual(len(branch["policy"][direction].get(action, [])), 16)
            self.assertLess(len(json.dumps(result).encode()), 1048576)
        self.assertNotEqual(render("agentgateway", capacity_values(257), check=False).returncode, 0)
        # 256 API endpoints plus the shared proxy is independently over capacity.
        rejected = render("agentgateway", capacity_values(256, inspected=1), check=False)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("256 unique endpoints", rejected.stderr)

    def test_listener_reservation(self):
        rendered = render("agentgateway", capacity_values(62, inspected=62))
        self.assertEqual(len(resource(rendered, "Gateway", "infra-agentgateway-gateway")["spec"]["listeners"]), 64)
        rejected = render("agentgateway", capacity_values(63, inspected=63), check=False)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("62 providers", rejected.stderr)

    def test_compact_destination_policy_preserves_sparse_pdf_override(self):
        for override in (False, True):
            with self.subTest(override=override):
                values = capacity_values(1)
                binding = values["external-api-providers"][0]
                values["external-api-providers"] = []
                values["self-hosted-api-providers"] = [binding]
                binding.pop("providerId")
                binding["credentialSources"] = ["none"]
                values["docling"] = {"enabled": True, "mode": "internal"}
                binding["models"] = [
                    {"name": f"remote/openrouter/vendor-name/model-family-2026-{index:03}",
                     "upstreamModel": f"vendor-name/model-family-2026-{index:03}"}
                    for index in range(100)
                ]
                selected = binding["models"][0]
                if override:
                    selected.update(piiMode="disabled", supportsImages=True, attachments={
                        "documents": {"mode": "extract-text", "pdf": {
                            "mode": "render-images", "maxRenderedPages": 10}},
                        "images": {"mode": "forward-normalized", "policy": "unchecked"},
                    })
                    binding["models"][1]["attachments"] = {
                        "documents": {"mode": "block", "pdf": {"mode": "block"}}}
                    binding["models"][2]["attachments"] = {"documents": {
                        "mode": "block", "pdf": {"mode": "extract-text"}}}
                values["authKeycloak"]["agentgatewayClientRoles"] = ["llm:invoke", *[
                    f"model:{model['name']}:invoke" for model in binding["models"]]]
                rendered = render("agentgateway", values)
                traffic = resource(rendered, "AgentgatewayPolicy", "ai-provider-0-api-processing")["spec"]["traffic"]
                for branch in traffic["extProc"]["conditional"]:
                    expression = branch["policy"]["metadataContext"]["neurwerk.destination_policy"]["destination_policy"]
                    self.assertIn(".with(rows,", expression)
                    self.assertLessEqual(len(expression), 16384)
                    if override:
                        expected = json.dumps({selected["name"]: "render-images",
                                               binding["models"][1]["name"]: "block",
                                               binding["models"][2]["name"]: "extract-text"}, separators=(",", ":"))
                        self.assertIn('"pdf_modes": ' + expected, expression)
                        self.assertNotIn('"pdf_modes": rows.mapValues', expression)
                        expected_limit = json.dumps({selected["name"]: 10}, separators=(",", ":"))
                        self.assertIn('"pdf_max_rendered_pages": ' + expected_limit, expression)
                        self.assertNotIn('"pdf_max_rendered_pages": rows.mapValues', expression)
                    else:
                        self.assertNotIn('"pdf_modes"', expression)
                        self.assertNotIn('"pdf_max_rendered_pages"', expression)
                    self.assertNotIn('"pdf_fallbacks"', expression)

    def test_one_hundred_models_keep_native_dispatch_within_expression_limits(self):
        values = capacity_values(1)
        binding = values["external-api-providers"][0]
        binding["models"] = [{"name": f"remote/openrouter/vendor-name/model-family-2026-{index:03}", "upstreamModel": f"vendor-name/model-family-2026-{index:03}"}
                             for index in range(100)]
        values["authKeycloak"]["agentgatewayClientRoles"] = ["llm:invoke", *[
            f"model:{model['name']}:invoke" for model in binding["models"]]]
        rendered = render("agentgateway", values)
        self.assertEqual(len(resource(rendered, "Gateway", "infra-agentgateway-gateway")["spec"]["listeners"]), 1)
        models = [doc for doc in documents(rendered) if doc["kind"] == "AgentgatewayModel"
                  and doc["spec"]["visibility"] == "Public"]
        self.assertEqual(len(models), 100)
        for model in models:
            self.assertTrue(model["spec"]["virtualModel"]["conditional"]["targets"])
        route = resource(rendered, "HTTPRoute", "ai-provider-0-api-override")
        self.assertEqual(len(route["spec"]["rules"]), 1)
        self.assertEqual(route["spec"]["rules"][0]["name"], "models")
        for document in documents(rendered):
            if document["kind"] != "AgentgatewayPolicy":
                continue
            traffic = document["spec"].get("traffic", {})
            branches = traffic.get("transformation", {}).get("conditional", [])
            self.assertLessEqual(len(branches), 16)
            for branch in branches:
                self.assertLessEqual(len(branch["condition"]), 16384)
                for direction in ["request", "response"]:
                    policy = branch["policy"].get(direction, {})
                    self.assertLessEqual(len(policy.get("metadata", {})), 16)
                    self.assertLessEqual(len(policy.get("remove", [])), 16)
            for branch in traffic.get("extProc", {}).get("conditional", []):
                for namespace in branch["policy"]["metadataContext"].values():
                    for expression in namespace.values():
                        self.assertLessEqual(len(expression), 16384)


class CredentialModeTests(unittest.TestCase):
    """Evaluate the rendered admission → stripping → route/dispatch chain."""

    def test_local_stream_timestamp_setting_reaches_direct_and_rerouted_dispatch(self):
        for enabled in (False, True):
            values = binding_values()
            values["external-api-providers"][0]["localReroute"] = "local-chat"
            values["aiGateway"]["selfHosted"] = {
                "enabled": True, "chatBindingId": "local",
                "transcription": {"enabled": True, "upstreamURL": "https://whisper.example.test",
                                  "upstreamModel": "runtime/whisper"},
            }
            values["authKeycloak"]["agentgatewayClientRoles"].append("model:self-hosted/stt-general:invoke")
            if enabled:
                values["self-hosted-api-providers"][0]["normalizeStreamCreated"] = True
            rendered = render("agentgateway", values)
            route = resource(rendered, "HTTPRoute", "ai-local-api")
            rule, = route["spec"]["rules"]
            self.assertEqual(rule["matches"], [
                {"method": "POST", "path": {"type": "PathPrefix", "value": "/self-hosted/api"}},
            ])
            self.assertEqual(rule["backendRefs"],
                             [{"group": "agentgateway.dev", "kind": "AgentgatewayModel", "name": "*"}])
            native = resource(rendered, "AgentgatewayPolicy", "ai-native-whisper-processing")
            processor, = native["spec"]["traffic"]["extProc"]["conditional"]
            self.assertIn("neurwerk.native_admission", processor["policy"]["metadataContext"])
            self.assertNotIn("neurwerk.destination_policy", processor["policy"]["metadataContext"])
            for binding in ("local", "openai"):
                policy = resource(rendered, "AgentgatewayPolicy", f"ai-{binding}-api-processing")
                traffic = policy["spec"]["traffic"]
                branches = traffic["extProc"]["conditional"]
                if binding == "local":
                    expression, = traffic["authorization"]["policy"]["matchExpressions"]
                    revision = re.search(r'policy_revision == "([a-f0-9]+)"', expression).group(1)
                    for method, path, allowed in (
                        ("POST", "/local/api/v1/chat/completions", False),
                        ("POST", "/self-hosted/api/v1/chat/completions", True),
                        ("POST", "/self-hosted/api/v1/chat/completions/extra", False),
                        ("POST", "/self-hosted/api/v1/audio/transcriptions", False),
                        ("GET", "/self-hosted/api/v1/chat/completions", False),
                    ):
                        identity = {
                            "contract_version": 1, "policy_revision": revision, "entry_mode": "api",
                            "principal_id": "synthetic-caller", "method": method, "path": path,
                            "permissions": ["llm:invoke", "model:local-chat:invoke"],
                            "provider_credential_source": "none", "provider_headers": [],
                        }
                        self.assertEqual(self.value(expression, {"jwt": {}, "metadata": {
                            "neurwerk_identity": identity}}), allowed, (method, path))
                for branch in branches:
                    metadata = branch["policy"]["metadataContext"]["neurwerk.destination_policy"]
                    models = self.value(metadata["model_bindings"], {})
                    targets = self.value(metadata["reroute_targets"], {})
                    if binding == "local":
                        self.assertIs(models["local-chat"]["normalize_stream_created"], enabled)
                        context = metadata["request_context"]
                        self.assertIn('"/self-hosted/api"', context)
                        self.assertNotIn('"/local/api"', context)
                    else:
                        self.assertIs(models["example-chat"]["normalize_stream_created"], False)
                        self.assertIs(targets["local-chat"]["normalize_stream_created"], enabled)

    def test_stream_timestamp_setting_rejects_invalid_type_and_remote_backend(self):
        for group, setting in (("self-hosted-api-providers", "true"),
                               ("self-hosted-api-providers", 1),
                               ("external-api-providers", True)):
            values = binding_values()
            values[group][0]["normalizeStreamCreated"] = setting
            with self.subTest(group=group, setting=setting):
                self.assertNotEqual(render("agentgateway", values, check=False).returncode, 0)

    @classmethod
    def setUpClass(cls):
        cls.values = binding_values()
        cls.values["external-api-providers"][0]["localReroute"] = "local-chat"
        cls.values["mcp-servers"] = {
            "enabled": True, "studioSetup": {"enabled": True}, "contextforgeRoutesEnabled": ["context7"],
            "catalog": {"presets": {"context7": {"enabled": True}}},
        }
        cls.values["authKeycloak"]["agentgatewayClientRoles"].append("mcp:context7:invoke")
        cls.rendered = render("agentgateway", cls.values)

    @staticmethod
    def value(expression, context):
        env = Environment()
        program = env.program(env.compile(expression), functions={
            "raw": lambda headers: celtypes.MapType({
                key: value if isinstance(value, celtypes.ListType) else celtypes.ListType([value])
                for key, value in headers.items()
            }),
            "uuid": lambda: celtypes.StringType("synthetic-request"),
            "toJson": lambda value: celtypes.StringType(json.dumps(value, cls=CELJSONEncoder)),
            "substring": lambda value, start: celtypes.StringType(value[int(start):]),
        })
        result = program.evaluate({key: json_to_cel(value) for key, value in context.items()})
        return json.loads(json.dumps(result, cls=CELJSONEncoder))

    def test_private_websocket_skips_sampling_and_rejects_supplied_trace_headers(self):
        values = binding_values()
        values["external-api-providers"][0]["websocket"] = True
        rendered = render("agentgateway", values)
        gateway = resource(rendered, "AgentgatewayParameters", "infra-agentgateway-parameters")["spec"]["rawConfig"]
        defaults = gateway["config"]["tracing"]
        self.assertIs(defaults["randomSampling"], True)
        listener = resource(rendered, "AgentgatewayPolicy", "ws-upstream-default-deny")["spec"]
        self.assertEqual(listener["targetRefs"], [{"group": "gateway.networking.k8s.io", "kind": "Gateway",
                                                  "name": "infra-agentgateway-gateway", "sectionName": "ws-upstream"}])
        tracing = listener["frontend"]["tracing"]
        self.assertEqual((tracing["url"], tracing["protocol"]), (defaults["otlpEndpoint"], defaults["otlpProtocol"].upper()))
        # AgentGateway selects one sampler before the route's header allowlist runs.
        for sampler in ("randomSampling", "clientSampling", "parentNotSampled"):
            self.assertIs(self.value(tracing[sampler], {}), False, sampler)

        peer = {"subjectCn": "monitor-agentgateway-extproc"}
        trace = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
        for name, headers in [
            ("ws-key-refresh", {"content-type": "application/json", "content-length": "2"}),
            ("ws-out-openai-override", {"upgrade": "websocket", "connection": "Upgrade", "sec-websocket-version": "13",
                                        "sec-websocket-key": "a" * 22 + "==", "authorization": "Bearer synthetic"}),
        ]:
            match, = resource(rendered, "HTTPRoute", name)["spec"]["rules"][0]["matches"]
            path = match["path"]["value"]
            request = {"method": match["method"], "path": path, "pathAndQuery": path, "headers": headers}
            traffic = resource(rendered, "AgentgatewayPolicy", name)["spec"]["traffic"]
            expression, = traffic["authorization"]["policy"]["matchExpressions"]
            self.assertTrue(self.value(expression, {"source": peer, "request": request}), name)
            for other in ({"subjectCn": "other"}, {**peer, "connectHeaders": {"host": "other"}}):
                self.assertFalse(self.value(expression, {"source": other, "request": request}), name)
            for extra in [
                {"traceparent": trace}, {"traceparent": [trace, trace]}, {"traceparent": trace.upper()},
                {"traceparent": trace.replace("a", "0")}, {"traceparent": trace.replace("b", "0")},
                {"traceparent": trace[:-1] + "0"}, {"traceparent": trace, "cookie": "invalid"},
                {"tracestate": "test=1"}, {"proxy-authorization": "invalid"},
            ]:
                context = {"source": peer, "request": dict(request, headers=headers | extra)}
                self.assertFalse(self.value(expression, context), (name, extra))

    def test_websocket_proof_comes_only_from_bridge_on_api_and_inspected_upgrades(self):
        values = binding_values()
        values["external-api-providers"][0]["websocket"] = True
        rendered = render("agentgateway", values)
        proof = "2000000000." + "a" * 64
        check, response, handoff = "x-neurwerk-ws-check", "x-neurwerk-ws-proof", "x-neurwerk-ws-context"
        for listener, entry, path in [("api-bindings", "api-override", "/override/bindings/openai/v1/responses"),
                                      ("inspect-openai", "proxy", "/v1/responses")]:
            with self.subTest(listener=listener):
                pre = resource(rendered, "AgentgatewayPolicy", f"ai-admission-{listener}")["spec"]["traffic"]
                auth = pre["extAuth"]["conditional"][0]["policy"]["http"]
                self.assertTrue({check, response, handoff}.isdisjoint(auth["allowedRequestHeaders"]))
                headers = {"authorization": "Bearer provider", "upgrade": "websocket", "connection": "Upgrade",
                           "sec-websocket-version": "13", "sec-websocket-key": "a" * 22 + "==",
                           check: "forged", response: "forged", handoff: "forged"}
                if entry != "proxy":
                    headers["authorization-neurwerk"] = "Bearer platform"
                request = {"method": "GET", "path": path, "pathAndQuery": path, "headers": headers}
                context = {"jwt": {}, "request": request, "source": {"connectHeaders": {"proxy-authorization": "Basic synthetic"}},
                           "extauthz": {"request_id": "test", "principal_id": "user", "credential_id": "key",
                                       "credential_kind": "personal", "account_email": None, "permissions": ["llm:invoke"]}}
                marker = auth["addRequestHeaders"][check]
                self.assertEqual(self.value(marker, context), "1")
                self.assertIsNone(self.value(marker, {"request": dict(request, method="POST")}))
                expression = auth["responseMetadata"]["key_proof"]
                for bad in ({}, {response: [proof, proof]}):
                    self.assertEqual(self.value(expression, {"response": {"headers": bad}}), "")
                context["extauthz"]["key_proof"] = self.value(expression, {"response": {"headers": {response: proof}}})
                branch, = [item["policy"] for item in pre["transformation"]["conditional"]
                           if self.value(item["condition"], context)]
                transform = branch["request"]
                identity = self.value(transform["metadata"]["neurwerk_identity"], context)
                self.assertNotIn("key_proof", identity)
                context["metadata"] = {"neurwerk_identity": identity}
                for action in transform["set"]:
                    if self.value(action["value"], context) is None:
                        headers.pop(action["name"], None)
                for header in transform["remove"]:
                    headers.pop(header, None)
                self.assertTrue({check, response, handoff}.isdisjoint(headers))
                self.assertTrue({check, response, handoff}.issubset(branch["response"]["remove"]))
                post = resource(rendered, "AgentgatewayPolicy", f"ws-in-openai-{entry}")["spec"]["traffic"]
                self.assertTrue(self.value(post["authorization"]["policy"]["matchExpressions"][0], context))
                action, = post["transformation"]["request"]["set"]
                self.assertEqual(action["name"], handoff)
                payload = json.loads(self.value(action["value"], context))
                self.assertEqual(payload["key_proof"], proof)
                self.assertIsNone(payload["app_id"])
                self.assertIsNone(payload["expires_at"])
                self.assertNotIn("key_proof", payload["request_context"])
                if entry != "proxy":
                    context["jwt"] = {"sub": "user", "azp": "agentgateway", "exp": 2000000000,
                                      "resource_access": {"agentgateway": {"roles": ["llm:invoke"]}}}
                    context["metadata"]["neurwerk_identity"] = self.value(transform["metadata"]["neurwerk_identity"], context)
                    jwt_payload = json.loads(self.value(action["value"], context))
                    self.assertIsNone(jwt_payload["key_proof"])
                    self.assertEqual((jwt_payload["app_id"], jwt_payload["expires_at"]), ("agentgateway", 2000000000))

    def chain(self, lines, *, binding="openai", discovery=False, roles=None, rendered=None, dedicated=True,
              oidc=False, operation="chat/completions", source=None, codex=False, token_type="Bearer",
              extproc_mutation=None):
        rendered = rendered or self.rendered
        mcp = binding == "mcp-context7"
        source = source or ("none" if mcp or binding == "local" else "global")
        owner = next(owner for owner in catalog_owners(catalog(rendered)) if owner["id"] == binding)
        endpoint = next((route for route in owner["routes"] if route["entry_mode"] == "api"
                         and route["provider_credential_source"] == source), None)
        if endpoint is None:
            return False, {}
        path = "/" + endpoint["url"].split("/", 3)[3]
        if not mcp:
            path += "/" + ("models" if discovery else operation)
        headers = {}
        for name, value in lines:
            name = name.lower()
            if name in headers:
                previous = headers[name]
                headers[name] = [*previous, value] if isinstance(previous, list) else [previous, value]
            else:
                headers[name] = value
        if dedicated:
            headers.setdefault("authorization-neurwerk" if source == "override" else "authorization", "Bearer synthetic-platform")
        context = {
            "jwt": ({"sub": "synthetic-user", "typ": token_type, "azp": "agentgateway", "resource_access": {
                "agentgateway": {"roles": roles if roles is not None else [
                    "llm:invoke", "model:example-chat:invoke", "model:local-chat:invoke",
                    "provider:openai:global-use", "mcp:context7:invoke"]}}} if oidc else {}), "extauthz": {
                "contract_version": 1, "principal_id": "synthetic-user", "request_id": "synthetic-request",
                "credential_id": "synthetic-key", "credential_kind": "personal", "account_email": None,
                "permissions": roles if roles is not None else [
                    "llm:invoke", "model:example-chat:invoke", "model:local-chat:invoke",
                    "provider:openai:global-use", "mcp:context7:invoke",
                ],
            },
            "request": {"path": path, "method": "GET" if discovery else "POST", "headers": headers},
            "metadata": {},
        }
        traffic = resource(rendered, "AgentgatewayPolicy", "ai-admission-api-bindings")["spec"]["traffic"]
        credential = traffic["extAuth"]["conditional"][0]["policy"]["http"]["addRequestHeaders"]["authorization"]
        if not self.value(credential, context):
            return False, context
        if not self.value(traffic["authorization"]["policy"]["matchExpressions"][0], context):
            return False, context
        branches = [branch for branch in traffic["transformation"]["conditional"]
                    if self.value(branch["condition"], context)]
        self.assertEqual(len(branches), 1)
        transform = branches[0]["policy"]["request"]
        for name, expression in transform["metadata"].items():
            context["metadata"][name] = self.value(expression, context)
        for action in transform.get("set", []):
            headers[action["name"]] = self.value(action["value"], context)
        for name in transform.get("remove", []):
            headers.pop(name, None)
        inherited = resource(rendered, "AgentgatewayPolicy", "ai-route-default-deny-api-bindings")["spec"]["traffic"]
        suffix = "-override" if source == "override" and not codex else ""
        name = ("mcp-context7-policy" if mcp else f"ai-{binding}{suffix}-model-discovery-processing"
                if discovery else f"ai-{binding}-api{suffix}-processing")
        route = resource(rendered, "AgentgatewayPolicy", name)["spec"]["traffic"]
        admitted = self.value(route["authorization"]["policy"]["matchExpressions"][0], context)
        if admitted and not discovery:
            # The extProc contract receives the same frozen source after both sensitive
            # headers are gone; it must not infer source from the remaining headers.
            extproc = route["extProc"]
            if "conditional" in extproc:
                extproc = next(branch["policy"] for branch in extproc["conditional"]
                               if self.value(branch["condition"], context))
            request_context = self.value(
                extproc["metadataContext"]["neurwerk.destination_policy"]["request_context"], context)
            # httpproxy.rs applies extProc before transformation and header modifiers
            # within PostRouting. Model trusted response mutations at that boundary.
            if extproc_mutation is not None:
                extproc_mutation(headers)
            transform = route["transformation"]
            if "conditional" in transform:
                transform = next(branch["policy"] for branch in transform["conditional"]
                                 if self.value(branch["condition"], context))
            for name, expression in transform["request"].get("metadata", {}).items():
                context["metadata"][name] = self.value(expression, context)
            for action in transform["request"].get("set", []):
                headers[action["name"]] = self.value(action["value"], context)
            for name in transform["request"].get("remove", []):
                headers.pop(name, None)
            self.assertEqual(request_context, context["metadata"]["neurwerk_admission"])
        if admitted:
            modifiers = route.get("headerModifiers", inherited.get("headerModifiers", {}))
            for name in modifiers.get("request", {}).get("remove", []):
                headers.pop(name, None)
        return admitted, context

    def test_contextforge_identity_is_sanitized_then_preserved_after_extproc(self):
        header = "x-contextforge-account-email"
        # Every listener branch must sanitize caller identity, including branches
        # outside the MCP route exercised below.
        for policy in documents(self.rendered):
            if policy["kind"] != "AgentgatewayPolicy":
                continue
            traffic = policy["spec"].get("traffic", {})
            if traffic.get("phase") != "PreRouting":
                continue
            for branch in traffic.get("transformation", {}).get("conditional", []):
                self.assertIn(header, branch["policy"]["request"]["remove"], policy["metadata"]["name"])

        for oidc in [False, True]:
            for trusted_email in [None, "trusted@example.test"]:
                with self.subTest(oidc=oidc, trusted_email=trusted_email):
                    def mutate(headers):
                        self.assertNotIn(header, headers, "caller identity reached extProc")
                        if trusted_email is not None:
                            headers[header] = trusted_email

                    admitted, context = self.chain([
                        ("X-ContextForge-Account-Email", "spoofed@example.test"),
                        (header, "second-spoof@example.test"),
                    ], binding="mcp-context7", oidc=oidc, extproc_mutation=mutate)
                    self.assertTrue(admitted)
                    self.assertEqual(context["request"]["headers"].get(header), trusted_email)

    def test_legacy_headers_are_ignored_without_identity_fallback(self):
        for lines in [
            [("X-Neurwerk-Credential-Mode", value)]
            for value in ["", " ", "Global", "NONE", "unknown", "global,none", "global,global", "global\n"]
        ] + [[("X-Neurwerk-Credential-Mode", "global"), ("x-neurwerk-credential-mode", "global")],
             [("X-Neurwerk-Authorization", "Bearer ignored-one"), ("x-neurwerk-authorization", "Bearer ignored-two")]]:
            with self.subTest(lines=lines):
                admitted, context = self.chain(lines)
                self.assertTrue(admitted)
                self.assertNotIn("x-neurwerk-credential-mode", context["request"]["headers"])
        self.assertFalse(self.chain([("x-neurwerk-authorization", "Bearer synthetic")], dedicated=False)[0])
        self.assertFalse(self.chain([("authorization-neurwerk", "Bearer one"),
                                     ("Authorization-Neurwerk", "Bearer two"),
                                     ("authorization", "Bearer provider")], source="override")[0])
        admitted, context = self.chain([("authorization-neurwerk", "Bearer one"),
                                       ("Authorization-Neurwerk", "Bearer two")])
        self.assertTrue(admitted)
        self.assertIn("authorization-neurwerk", context["metadata"]["neurwerk_identity"]["stripped_credential_headers"])
        # Explicit identity extraction cannot fall back even to an otherwise valid OIDC bearer.
        expression = resource(self.rendered, "AgentgatewayPolicy", "ai-admission-api-bindings")[
            "spec"]["traffic"]["jwtAuthentication"]["location"]["expression"]
        self.assertEqual(self.value(expression, {"request": {"path": "/override/bindings/openai/v1/models", "headers": {
            "x-neurwerk-credential-mode": "global", "authorization": "Bearer synthetic-oidc",
            "x-neurwerk-authorization": "invalid-platform-key",
        }}}), "")
        self.assertEqual(self.value(expression, {"request": {"path": "/bindings/openai/v1/models", "headers": {
            "x-neurwerk-credential-mode": "global", "authorization": "Bearer synthetic-oidc",
        }}}), "synthetic-oidc")

    def test_global_none_stripping_and_frozen_dispatch(self):
        for binding, mode in [("openai", "global"), ("local", "none"), ("mcp-context7", "none")]:
            with self.subTest(binding=binding):
                admitted, context = self.chain([
                    ("X-NeUrWeRk-CrEdEnTiAl-MoDe", f" \t{mode}\t "),
                    ("authorization", "Bearer incidental"),
                    ("x-agentgateway-auth-context", '{"provider_credential_source":"override"}'),
                ], binding=binding)
                self.assertTrue(admitted)
                headers = context["request"]["headers"]
                for name in ["authorization", "x-neurwerk-authorization", "x-neurwerk-credential-mode",
                             "x-agentgateway-auth-context"]:
                    self.assertNotIn(name, headers)
                self.assertEqual(context["metadata"]["neurwerk_admission"]["provider_credential_source"], mode)
                if binding == "openai":
                    context["extproc"] = {"neurwerk.request_context": {
                        "dispatch_destination_id": "example-chat", "dispatch_binding_id": "openai",
                    }}
                    model = next(doc for doc in documents(self.rendered) if doc["kind"] == "AgentgatewayModel"
                                 and "virtualModel" in doc["spec"] and doc["spec"]["match"]["model"] == "example-chat")
                    targets = [target for target in model["spec"]["virtualModel"]["conditional"]["targets"]
                               if self.value(target["when"], context)]
                    self.assertEqual(len(targets), 1)
                    self.assertTrue(targets[0]["modelRef"]["name"].endswith("-global"))
                    context["extproc"]["neurwerk.request_context"].update(
                        dispatch_destination_id="local-chat", dispatch_binding_id="local")
                    targets = [target for target in model["spec"]["virtualModel"]["conditional"]["targets"]
                               if self.value(target["when"], context)]
                    self.assertEqual(len(targets), 1)
                    self.assertTrue(targets[0]["modelRef"]["name"].endswith("-local-reroute"))

    def test_incidental_bearer_and_unexpected_credentials_fail_closed(self):
        for extra in [
            [("authorization", "")], [("authorization", "Basic incidental")],
            [("authorization", "Bearer")], [("authorization", "Bearer with space")],
            [("authorization", "Bearer one"), ("Authorization", "Bearer two")],
        ]:
            for binding, mode in [("openai", "global"), ("local", "none")]:
                with self.subTest(extra=extra, mode=mode):
                    self.assertFalse(self.chain(extra, binding=binding)[0])
        for header in ["x-api-key", "x-goog-api-key", "api-key", "authorization-neurwerk", "proxy-authorization", "cookie"]:
            admitted, context = self.chain([(header, "ignored")])
            self.assertTrue(admitted)
            self.assertNotIn(header, context["request"]["headers"])

    def test_eligibility_permissions_and_override_never_fall_back(self):
        for binding, mode, extra in [
            ("openai", "override", []), ("openai", "override", [("x-api-key", "synthetic")]),
            ("openai", "override", [("authorization", "Bearer one"), ("Authorization", "Bearer two")]),
            ("openai", "override", [("authorization", "Bearer malformed token")]),
        ]:
            with self.subTest(binding=binding, mode=mode, extra=extra):
                self.assertFalse(self.chain(extra, binding=binding, source=mode)[0])
        for header in ["x-api-key", "x-goog-api-key", "api-key"]:
            admitted, context = self.chain([("authorization", "Bearer synthetic-provider"),
                                           (header, "ignored")], source="override")
            self.assertTrue(admitted)
            self.assertEqual(context["request"]["headers"]["authorization"], "Bearer synthetic-provider")
            self.assertNotIn(header, context["request"]["headers"])
            self.assertIn(header, context["metadata"]["neurwerk_identity"]["stripped_credential_headers"])
        self.assertFalse(self.chain([("x-neurwerk-credential-mode", "global")], roles=["llm:invoke"])[0])
        admitted, context = self.chain([("x-neurwerk-credential-mode", "override"),
                                         ("authorization", "Bearer synthetic-provider")], source="override")
        self.assertTrue(admitted)
        self.assertEqual(context["request"]["headers"]["authorization"], "Bearer synthetic-provider")
        self.assertEqual(context["metadata"]["neurwerk_admission"]["provider_credential_source"], "override")
        context["extproc"] = {"neurwerk.request_context": {
            "dispatch_destination_id": "local-chat", "dispatch_binding_id": "local",
        }}
        model = next(doc for doc in documents(self.rendered) if doc["kind"] == "AgentgatewayModel"
                     and doc["spec"].get("match", {}).get("model") == "example-chat")
        self.assertFalse(any(self.value(target["when"], context)
                             for target in model["spec"]["virtualModel"]["conditional"]["targets"]))
        values = copy.deepcopy(self.values)
        values["infraAgentgatewayWrapperSecrets"]["providerCredentials"].pop("example-openai-key")
        self.assertFalse(self.chain([("x-neurwerk-credential-mode", "global")], rendered=render("agentgateway", values))[0])

    def test_discovery_keeps_identity_and_normalized_mode_without_provider_credential(self):
        for binding, mode in [("openai", "global"), ("openai", "override"), ("local", "none")]:
            with self.subTest(binding=binding, mode=mode):
                admitted, context = self.chain([("x-neurwerk-credential-mode", f"\t{mode} ")],
                                                 binding=binding, discovery=True, source=mode)
                self.assertTrue(admitted)
                self.assertNotIn("x-neurwerk-credential-mode", context["request"]["headers"])
                self.assertEqual(context["request"]["headers"]["authorization"], "Bearer synthetic-platform")
                admitted, context = self.chain([
                    ("x-neurwerk-credential-mode", mode), ("authorization", "Bearer synthetic-provider"),
                ], binding=binding, discovery=True, source=mode)
                self.assertTrue(admitted)
                self.assertIn("authorization", context["request"]["headers"])
                if mode == "override":
                    self.assertEqual(context["request"]["headers"]["authorization"], "Bearer synthetic-platform")
        self.assertTrue(self.chain([("x-neurwerk-credential-mode", "none")], discovery=True)[0])
        self.assertFalse(self.chain([("x-neurwerk-credential-mode", "global")], discovery=True, roles=["llm:invoke"])[0])
        self.assertTrue(self.chain([("x-neurwerk-credential-mode", "override"), ("api-key", "synthetic")], discovery=True)[0])
        self.assertTrue(self.chain([("x-neurwerk-credential-mode", "override"),
                                    ("Cookie", "synthetic=value")], discovery=True)[0])

    def test_no_mode_header_is_required(self):
        for binding, extra in [("openai", []), ("local", []),
                               ("openai", [("authorization", "Bearer synthetic-provider")])]:
            self.assertTrue(self.chain(extra, binding=binding)[0])
        for binding, discovery in [("mcp-context7", False), ("openai", True)]:
            admitted, _ = self.chain([], binding=binding, discovery=discovery)
            self.assertTrue(admitted)
        self.assertFalse(self.chain([], discovery=True, dedicated=False)[0])

    def test_oidc_mode_keeps_identity_for_discovery_and_strips_it_for_inference(self):
        self.assertFalse(self.chain([], oidc=True, discovery=True, token_type="ID")[0])
        for discovery in [False, True]:
            admitted, context = self.chain([
                ("authorization", "Bearer synthetic-oidc"),
                ("x-neurwerk-credential-mode", "global"),
            ], dedicated=False, oidc=True, discovery=discovery)
            self.assertTrue(admitted)
            self.assertEqual(context["metadata"]["neurwerk_identity"]["provider_credential_source"], "global")
            self.assertEqual("authorization" in context["request"]["headers"], discovery)
        self.assertTrue(self.chain([("authorization", "Bearer synthetic-oidc"),
                                     ("x-neurwerk-credential-mode", "override")],
                                    dedicated=False, oidc=True)[0])
        self.assertTrue(self.chain([("authorization", "Bearer synthetic-oidc")],
                                   binding="mcp-context7", dedicated=False, oidc=True)[0])
        self.assertTrue(self.chain([("authorization", "Bearer synthetic-oidc")],
                                   discovery=True, dedicated=False, oidc=True)[0])

    def test_exact_anthropic_header_and_codex_oauth_are_preserved(self):
        for lines, expected in [
            ([("x-api-key", "synthetic-anthropic")], True),
            ([("authorization", "Bearer synthetic-provider")], False),
        ]:
            admitted, context = self.chain([("x-neurwerk-credential-mode", "override"), *lines],
                                             binding="anthropic", operation="messages", source="override")
            self.assertEqual(admitted, expected)
            if admitted:
                self.assertEqual(context["request"]["headers"]["x-api-key"], "synthetic-anthropic")
        values = copy.deepcopy(self.values)
        codex = values["external-api-providers"].pop(0)
        codex.update(upstreamURL="https://chatgpt.com/backend-api/codex", credentialSources=["override"],
                     profiles=["openai-codex-responses-v1"], billingMode="included")
        codex.pop("authSecret")
        codex.pop("localReroute")
        values["external-subscription-providers"] = [codex]
        rendered = render("agentgateway", values)
        for selector in [[("x-neurwerk-credential-mode", "override")]]:
            admitted, context = self.chain([
                *selector, ("authorization", "Bearer synthetic.oauth.token"),
                ("chatgpt-account-id", "synthetic-account"), ("openai-beta", "responses=experimental"),
            ], rendered=rendered, operation="responses", source="override", codex=True)
            self.assertTrue(admitted)
            self.assertEqual(context["request"]["headers"]["authorization"], "Bearer synthetic.oauth.token")
            self.assertEqual(context["request"]["headers"]["chatgpt-account-id"], "synthetic-account")
        self.assertFalse(self.chain([("x-neurwerk-credential-mode", "global")], rendered=rendered,
                                    operation="responses", source="override", codex=True)[0])

    def test_stripping_log_fields_only_use_bounded_trusted_metadata(self):
        admitted, context = self.chain([("x-neurwerk-credential-mode", "global"),
                                         ("authorization", "Bearer never-log-this-value")])
        self.assertTrue(admitted)
        fields = resource(self.rendered, "AgentgatewayParameters", "infra-agentgateway-parameters")[
            "spec"]["rawConfig"]["frontendPolicies"]["accessLog"]["add"]
        safe = {key: self.value(fields[key], context) for key in [
            "neurwerk.stripped_credential_headers", "neurwerk.credential_mode",
            "neurwerk.credential_strip_reason", "neurwerk.request_id",
        ]}
        self.assertEqual(safe, {
            "neurwerk.stripped_credential_headers": ["x-neurwerk-credential-mode"],
            "neurwerk.credential_mode": "global", "neurwerk.credential_strip_reason": "warning: ignored credential headers",
            "neurwerk.request_id": "synthetic-request",
        })
        self.assertNotIn("never-log-this-value", json.dumps(safe))
        for extra, expected_removed, expected_admitted in [
            ([], ["x-neurwerk-credential-mode"], True),
            ([("authorization", "Bearer never-log-this-value")], ["x-neurwerk-credential-mode", "authorization"], True),
            ([("x-api-key", "never-log-this-value")], ["x-neurwerk-credential-mode", "x-api-key"], True),
        ]:
            with self.subTest(discovery_credentials=extra):
                admitted, discovery_context = self.chain([
                    ("x-neurwerk-credential-mode", " \toverride "), *extra,
                ], discovery=True, source="override")
                self.assertEqual(admitted, expected_admitted)
                removed = self.value(fields["neurwerk.stripped_credential_headers"], discovery_context)
                self.assertEqual(removed, expected_removed)
                self.assertNotIn("x-neurwerk-credential-mode", discovery_context["request"]["headers"])
                for name in removed:
                    if name != "authorization":
                        self.assertNotIn(name, discovery_context["request"]["headers"])
                self.assertNotIn("never-log-this-value", json.dumps(removed))
        context["metadata"] = {}
        self.assertEqual(self.value(fields["neurwerk.stripped_credential_headers"], context), [])
        for key in ["neurwerk.credential_mode", "neurwerk.credential_strip_reason"]:
            self.assertIsNone(self.value(fields[key], context))
