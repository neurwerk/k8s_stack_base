"""Opt-in real-controller check. COPILOT_TRANSLATOR is the pinned Go test binary."""

import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from helm import LINT_VALUES, documents, render
from test_copilot_proxy import inspection_tls


HERE = Path(__file__).parent
GATEWAY = "copilot-forward-proxy"
NAMESPACE = "infra-agentgateway"
PROCESSOR_NS = "monitor-agentgateway-extproc"
LOGIN = "login.example.org"


def enable_challenge(values):
    values["aiGateway"]["proxy"]["challenge"] = True
    values["aiGateway"]["copilotProxy"]["requestLogLevel"] = "debug"
    values["aiGateway"]["publicPassthrough"] = {"enabled": True, "reviewedHosts": [LOGIN]}
    values["infraAgentgatewayWrapper"] = {"forwardProxy": {
        "image": "ghcr.io/neurwerk/k8s-stack-agentgateway-extproc:0.33.0@sha256:" + "a" * 64}}


def fixture_manifests(directory, rendered=None):
    if rendered is None:
        values = yaml.safe_load((HERE / "controller/chat-values.yaml").read_text())
        enable_challenge(values)
        rendered = render("agentgateway", values, value_files=(LINT_VALUES,))
    kinds = {"HTTPRoute", "TCPRoute", "TLSRoute", "AgentgatewayPolicy", "AgentgatewayModel", "AgentgatewayBackend", "Gateway"}
    objects = []
    for obj in documents(rendered):
        name = obj["metadata"]["name"]
        if obj["kind"] in kinds and (
            "copilot" in name or name in {"infra-agentgateway-extauth-apikey-bridge-backend",
                                         "infra-agentgateway-extproc-backend", "infra-agentgateway-extproc-websocket",
                                         "forward-proxy-destination",
                                         "public-passthrough", "public-passthrough-log"}
        ):
            if obj["kind"] == "TLSRoute":
                # The mock lacks API-server conversion to the version the controller watches.
                obj["apiVersion"] = "gateway.networking.k8s.io/v1"
            objects.append(obj)
        if obj["kind"] == "ReferenceGrant" and name == "infra-agentgateway-extproc":
            objects.append(obj)
    for namespace in (NAMESPACE, PROCESSOR_NS):
        objects.append({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}})
    objects.append({
        "apiVersion": "gateway.networking.k8s.io/v1", "kind": "GatewayClass", "metadata": {"name": "agentgateway"},
        "spec": {"controllerName": "agentgateway.dev/agentgateway"},
    })
    objects.append({
        "apiVersion": "v1", "kind": "Service",
        "metadata": {"namespace": PROCESSOR_NS, "name": "monitor-agentgateway-extproc-service"},
        "spec": {"ports": [{"port": 9000, "name": "grpc"}, {"port": 9001, "name": "websocket"}]},
    })
    _, tls = inspection_tls(directory)
    objects.append({
        "apiVersion": "v1", "kind": "Secret", "type": "kubernetes.io/tls",
        "metadata": {"namespace": NAMESPACE, "name": "test-signer"},
        "data": {key: base64.b64encode(Path(tls[field]).read_bytes()).decode()
                 for key, field in (("tls.crt", "cert"), ("tls.key", "key"))},
    })
    return objects


class ControllerTranslationTest(unittest.TestCase):
    def test_native_model_route_and_policy_status(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            manifests, output = directory / "fixture.yaml", directory / "xds.json"
            manifests.write_text(yaml.safe_dump_all(fixture_manifests(directory)))
            subprocess.run(
                [os.environ["COPILOT_TRANSLATOR"], "-test.run=^TestTranslate$"], cwd=directory,
                env={"HOME": folder, "PATH": os.defpath, "FIXTURE_MANIFESTS": str(manifests),
                     "FIXTURE_OUTPUT": str(output)}, check=True, capture_output=True, timeout=60,
            )
            result = json.loads(output.read_text())
            statuses = {(obj["kind"], obj["metadata"]["name"]): obj["status"] for obj in result["status"]}
            route, = statuses["HTTPRoute", "ai-copilot-chat-copilot"]["parents"]
            self.assertEqual(route["parentRef"]["name"], GATEWAY)
            self.assertEqual(route["parentRef"]["sectionName"], "api-githubcopilot-com")
            for kind, field, name, expected in (
                ("HTTPRoute", "parents", "ai-copilot-chat-copilot", ("Accepted", "ResolvedRefs")),
                ("TCPRoute", "parents", "copilot-connect", ("Accepted", "ResolvedRefs")),
                ("AgentgatewayPolicy", "ancestors", "ai-copilot-chat-copilot-processing", ("Accepted", "Attached")),
                ("AgentgatewayPolicy", "ancestors", "copilot-connect", ("Accepted", "Attached")),
                ("AgentgatewayPolicy", "ancestors", "forward-proxy-destination", ("Accepted", "Attached")),
                ("AgentgatewayPolicy", "ancestors", "public-passthrough-log", ("Accepted", "Attached")),
                ("TLSRoute", "parents", "public-passthrough", ("Accepted", "ResolvedRefs")),
            ):
                parents = statuses[kind, name][field]
                self.assertTrue(parents, name)
                for parent in parents:
                    conditions = {c["type"]: c for c in parent["conditions"]}
                    for condition_type in expected:
                        condition = conditions[condition_type]
                        self.assertEqual(condition["status"], "True", (name, condition["reason"], condition["message"]))
            self.assertTrue(result["nativeRootRewrite"], "controller did not emit the empty-prefix rewrite")
            names = result["resources"]
            models = [name for (kind, name) in statuses if kind == "AgentgatewayModel"]
            self.assertEqual(len(models), 2)
            for model in models:
                parent, = statuses["AgentgatewayModel", model]["parents"]
                conditions = {c["type"]: c["status"] for c in parent["conditions"]}
                self.assertEqual((conditions["Accepted"], conditions["ResolvedRefs"]), ("True", "True"), model)
                self.assertTrue(any(key.startswith(f"model_route/{NAMESPACE}/{model}.") for key in names), model)


if __name__ == "__main__":
    unittest.main()
