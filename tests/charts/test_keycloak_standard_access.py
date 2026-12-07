"""Rendered ownership and separation contracts for standard Keycloak groups."""

from __future__ import annotations

import json
import unittest

import yaml

from catalog import catalog
from helm import env_value, render, resource
from test_agentgateway_inspection import binding_values

CHART = "keycloak/realm-config/realm-roles"
LLM = "/access/neurwerk-llm-all-users"
MCP = "/access/neurwerk-mcp-all-users"
APPLICATION = "/access/neurwerk-ai-application-users"
SPEECH = "/access/neurwerk-speech-default-users"
INITIAL_ADMIN_GATEWAY = "/access/neurwerk-initial-admin-gateway-permissions"


class KeycloakStandardAccessTests(unittest.TestCase):
    def test_canonical_groups_roles_composites_and_fresh_admin(self) -> None:
        rendered = render(CHART)
        groups = json.loads(env_value(rendered, "KC_ACCESS_GROUPS"))
        role_names = (
            "keycloak-admin,api-key-admin,opensearch-admin,langfuse-admin,pii-admin,mcp-admin,gateway-admin,"
            "platform-admin,studio-user"
        )
        expected = {
            f"/access/neurwerk-{role}s": {"realmRoles": [role]}
            for role in role_names.split(",")
        }
        expected.update({name: {"realmRoles": []} for name in (
            LLM, MCP, APPLICATION, SPEECH, INITIAL_ADMIN_GATEWAY, "/access/neurwerk-mcp-glitchtip-users",
            "/access/neurwerk-llm-default-users", "/access/neurwerk-mcp-default-users")})
        for group in expected.values():
            group["clientRoles"] = {"agentgateway": []}
        self.assertEqual(groups, expected)
        self.assertEqual(env_value(rendered, "KC_REALM_ROLES"), role_names)
        self.assertEqual(json.loads(env_value(rendered, "KC_REALM_ROLE_COMPOSITES")), {
            "platform-admin": [
                "keycloak-admin", "api-key-admin", "opensearch-admin",
                "langfuse-admin", "pii-admin", "mcp-admin", "gateway-admin", "studio-user",
            ],
        })
        self.assertEqual(json.loads(env_value(rendered, "KC_REALM_ROLE_COMPOSITE_OWNERSHIP")), {
            "platform-admin": [
                "keycloak-admin", "api-key-admin", "opensearch-admin",
                "langfuse-admin", "pii-admin", "mcp-admin", "gateway-admin", "studio-user",
            ],
        })
        self.assertEqual(env_value(rendered, "KC_PARENT_ROLE"), "keycloak-admin")
        self.assertEqual(env_value(rendered, "KC_CLIENT_ID"), "realm-management")
        self.assertEqual(
            env_value(rendered, "KC_CLIENT_ROLES"),
            "view-users,query-users,view-clients,view-realm,view-events",
        )
        admin = render("keycloak/realm-config/initial-admin", {})
        memberships = json.loads(env_value(admin, "KC_INITIAL_USER_GROUPS"))
        self.assertEqual(memberships, ["/access/neurwerk-platform-admins"])
        self.assertTrue(all(group in groups for group in memberships))

    def test_platform_admin_exclusions_only_filter_direct_grants(self) -> None:
        baseline = render(CHART)
        composites = json.loads(env_value(baseline, "KC_REALM_ROLE_COMPOSITES"))
        defaults = composites["platform-admin"]
        for exclusions in (["studio-user", "langfuse-admin"], ["gateway-admin"], defaults, []):
            with self.subTest(exclusions=exclusions):
                rendered = render(CHART, {"authKeycloak": {"platformAdminRoleExclusions": exclusions}})
                self.assertEqual(
                    json.loads(env_value(rendered, "KC_REALM_ROLE_COMPOSITES")),
                    {**composites, "platform-admin": [
                        role for role in defaults if role not in exclusions
                    ]},
                )
                self.assertEqual(
                    env_value(rendered, "KC_REALM_ROLE_COMPOSITE_OWNERSHIP"),
                    env_value(baseline, "KC_REALM_ROLE_COMPOSITE_OWNERSHIP"),
                )
                for name in ("KC_REALM_ROLES", "KC_ACCESS_GROUPS", "KC_PARENT_ROLE",
                             "KC_CLIENT_ID", "KC_CLIENT_ROLES"):
                    self.assertEqual(env_value(rendered, name), env_value(baseline, name))

    def test_legacy_single_slot_is_rejected_by_base_consumers(self) -> None:
        for chart in (CHART, "keycloak/server", "keycloak/realm-config/active-directory"):
            for legacy in ({}, {"realmRoles": ["catalog-admin"]}):
                with self.subTest(chart=chart, legacy=legacy):
                    result = render(chart, {"addonApplicationAccess": legacy}, check=False)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("addonApplicationAccess is no longer supported", result.stderr)

    def test_invalid_platform_admin_exclusions_fail_closed(self) -> None:
        for value, message in [
            *[(value, "must be a list") for value in (
                "", "langfuse-admin", {}, {"langfuse-admin": True}, False, True, 1, None,
            )],
            *[(value, "entries must be strings") for value in (
                [None], [False], [1], [{}], [[]],
            )],
            (["langfuse-admin", "langfuse-admin"], "duplicate role"),
            *[([role], "unknown direct application grant") for role in (
                "", "unknown-admin", "platform-admin", "sample-addon-admin", "sample-addon-user",
                "addon-user", "/access/neurwerk-platform-admins",
                "llm:invoke", "model:example:invoke", "mcp:example:invoke",
            )],
        ]:
            with self.subTest(value=value):
                result = render(CHART, {
                    "authKeycloak": {"platformAdminRoleExclusions": value},
                }, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("authKeycloak.platformAdminRoleExclusions", result.stderr)
                self.assertIn(message, result.stderr)

    def test_client_resource_grants_do_not_change_application_groups(self) -> None:
        selected = catalog()
        del selected["grantToAccessGroups"]  # Exercise the fail-closed chart default.
        model = "model:remote/openrouter/acme/model:invoke"
        mcp = "mcp:example:invoke"
        application = "application:assistant:invoke"
        speech = ["model:self-hosted/stt-general:invoke", "model:self-hosted/diarization-general:invoke"]
        provider = "provider:example:global-use"
        values = {
            "openrouterCatalog": selected,
            "authKeycloak": {
                "platformAdminRoleExclusions": ["langfuse-admin"],
                "agentgatewayClientRoles": ["llm:invoke", mcp, application, provider, *speech],
                "agentgatewayAccessGroups": {
                    LLM: ["llm:invoke", model, model, provider],
                    MCP: ["llm:invoke", mcp],
                    SPEECH: ["llm:invoke", *speech],
                    APPLICATION: ["llm:invoke", application, provider],
                },
            },
        }
        groups = json.loads(env_value(render(CHART, values), "KC_ACCESS_GROUPS"))
        oidc_roles = json.loads(env_value(render("keycloak/oidc/agentgateway", values), "KC_CLIENT_ROLES"))
        self.assertTrue({application, provider} <= set(oidc_roles))
        opted_in = {**values, "authKeycloak": {**values["authKeycloak"],
            "initialAdminGroups": json.dumps(["/access/neurwerk-platform-admins", INITIAL_ADMIN_GATEWAY]),
        }}
        admin = render("keycloak/realm-config/initial-admin", opted_in)
        self.assertIn(INITIAL_ADMIN_GATEWAY, json.loads(env_value(admin, "KC_INITIAL_USER_GROUPS")))
        opted_groups = json.loads(env_value(render(CHART, opted_in), "KC_ACCESS_GROUPS"))
        self.assertEqual(opted_groups, {**groups, INITIAL_ADMIN_GATEWAY: {
            "realmRoles": [], "clientRoles": {"agentgateway": oidc_roles},
        }})
        self.assertEqual(groups.pop(LLM), {
            "realmRoles": [], "clientRoles": {"agentgateway": ["llm:invoke", model, provider]},
        })
        self.assertEqual(groups.pop(MCP), {
            "realmRoles": [], "clientRoles": {"agentgateway": ["llm:invoke", mcp]},
        })
        self.assertEqual(groups.pop(SPEECH), {
            "realmRoles": [], "clientRoles": {"agentgateway": ["llm:invoke", *speech]},
        })
        self.assertEqual(groups.pop(APPLICATION), {
            "realmRoles": [], "clientRoles": {"agentgateway": ["llm:invoke", application, provider]},
        })
        self.assertEqual(len(groups), 13)
        self.assertTrue(all(
            group["clientRoles"] == {"agentgateway": []} for group in groups.values()
        ))

        for removed in (LLM, MCP, APPLICATION, SPEECH):
            with self.subTest(removed=removed):
                del values["authKeycloak"]["agentgatewayAccessGroups"][removed]
                updated = json.loads(env_value(render(CHART, values), "KC_ACCESS_GROUPS"))
                self.assertEqual(updated[removed]["clientRoles"], {"agentgateway": []})
                for name, group in groups.items():
                    self.assertEqual(updated[name], group)
        self.assertTrue(all(
            group["clientRoles"] == {"agentgateway": []} for group in updated.values()
        ))

    def test_glitchtip_users_have_only_explicit_mcp_grants(self) -> None:
        group = "/access/neurwerk-mcp-glitchtip-users"
        permissions = ["llm:invoke", "mcp:glitchtip:invoke"]
        values = {"authKeycloak": {"agentgatewayClientRoles": permissions,
                                  "agentgatewayAccessGroups": {group: permissions}}}
        groups = json.loads(env_value(render(CHART, values), "KC_ACCESS_GROUPS"))
        self.assertEqual(groups[group], {"realmRoles": [], "clientRoles": {"agentgateway": permissions}})
        self.assertTrue(all(not definition["clientRoles"]["agentgateway"]
                            for name, definition in groups.items() if name != group))
        values["authKeycloak"]["agentgatewayAccessGroups"][group] = []
        self.assertEqual(json.loads(env_value(render(CHART, values), "KC_ACCESS_GROUPS"))[group],
                         {"realmRoles": [], "clientRoles": {"agentgateway": []}})
        values["authKeycloak"]["agentgatewayClientRoles"].append("mcp:other:invoke")
        values["authKeycloak"]["agentgatewayAccessGroups"][group] = ["mcp:other:invoke"]
        self.assertNotEqual(render(CHART, values, check=False).returncode, 0)

    def test_published_catalog_drives_all_and_individual_groups_not_defaults(self) -> None:
        values = binding_values()
        default = "/access/neurwerk-mcp-default-users"
        individual = "/access/neurwerk-mcp-business-users"
        values["mcp-servers"] = {
            "enabled": True,
            "approvedHosts": ["tools.example.test"],
            "catalog": {"custom": [
                {"name": name, "enabled": enabled, "host": "tools.example.test"}
                for name, enabled in (("docs", True), ("records", True), ("disabled", False))
            ]},
        }
        auth = values["authKeycloak"]
        auth["agentgatewayClientRoles"].extend(
            f"mcp:{name}:invoke" for name in ("docs", "records", "disabled")
        )
        auth["agentgatewayMcpGroups"] = {individual: "records"}
        auth["agentgatewayAccessGroups"] = {default: ["llm:invoke", "mcp:docs:invoke"]}

        def groups():
            gateway = render("agentgateway", values)
            projected = resource(gateway, "ConfigMap", "agentgateway-access-catalog")
            published = yaml.safe_load(projected["data"]["values.yaml"])["authKeycloak"]
            auth.update(published)
            return json.loads(env_value(render(CHART, values), "KC_ACCESS_GROUPS"))

        initial = groups()
        self.assertEqual(set(initial[MCP]["clientRoles"]["agentgateway"]),
                         {"llm:invoke", "mcp:docs:invoke", "mcp:records:invoke"})
        self.assertEqual(initial[individual]["clientRoles"]["agentgateway"],
                         ["llm:invoke", "mcp:records:invoke"])
        self.assertNotIn("model:remote/example/model:invoke",
                         initial[LLM]["clientRoles"]["agentgateway"])
        self.assertIn("model:example-chat:invoke", initial[LLM]["clientRoles"]["agentgateway"])
        self.assertIn("provider:openai:global-use", initial[LLM]["clientRoles"]["agentgateway"])
        self.assertEqual(initial[default]["clientRoles"]["agentgateway"],
                         ["llm:invoke", "mcp:docs:invoke"])
        self.assertEqual(initial["/access/neurwerk-platform-admins"]["clientRoles"]["agentgateway"], [])

        values["mcp-servers"]["catalog"]["custom"][1]["enabled"] = False
        values["external-api-providers"][0]["enabled"] = False
        updated = groups()
        self.assertEqual(updated[individual]["clientRoles"]["agentgateway"], [])
        self.assertNotIn("mcp:records:invoke", updated[MCP]["clientRoles"]["agentgateway"])
        self.assertNotIn("model:example-chat:invoke", updated[LLM]["clientRoles"]["agentgateway"])
        self.assertNotIn("provider:openai:global-use", updated[LLM]["clientRoles"]["agentgateway"])
        self.assertEqual(initial[default], updated[default])

        auth["agentgatewayAccessGroups"][individual] = ["mcp:docs:invoke"]
        self.assertNotEqual(render(CHART, values, check=False).returncode, 0)

    def test_default_bundles_reject_cross_resource_grants(self) -> None:
        for group, role in (
            ("llm", "mcp:docs:invoke"),
            ("mcp", "model:example:invoke"),
            ("mcp", "provider:example:global-use"),
        ):
            with self.subTest(group=group, role=role):
                result = render(CHART, {"authKeycloak": {
                    "agentgatewayClientRoles": ["llm:invoke", role],
                    "agentgatewayAccessGroups": {
                        f"/access/neurwerk-{group}-default-users": [role],
                    },
                }}, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("cannot grant cross-resource role", result.stderr)

    def test_mapping_overrides_and_unsafe_grants_fail_closed(self) -> None:
        model = "model:example:invoke"
        mcp = "mcp:example:invoke"
        application = "application:assistant:invoke"
        provider = "provider:example:global-use"
        for auth, catalog_values, message in [
            ({"accessGroups": {}}, {}, "accessGroups is platform-owned"),
            ({"accessGroups": {LLM: {"realmRoles": ["platform-admin"]}}}, {}, "accessGroups is platform-owned"),
            ({"realmRoles": "platform-admin"}, {}, "realmRoles is platform-owned"),
            ({"realmRoleComposites": {}}, {}, "realmRoleComposites is platform-owned"),
            ({}, {"grantToAccessGroups": True}, "grantToAccessGroups must be false"),
            ({"agentgatewayAccessGroups": {"/access/neurwerk-platform-admins": [model]}}, {}, "only allowed for the standard resource groups"),
            ({"agentgatewayAccessGroups": {"/access/neurwerk-studio-users": ["llm:invoke"]}}, {}, "only allowed for the standard resource groups"),
            ({"agentgatewayAccessGroups": {"/access/custom": []}}, {}, "only allowed for the standard resource groups"),
            ({"agentgatewayAccessGroups": {LLM: [mcp]}}, {}, "cannot grant cross-resource role"),
            ({"agentgatewayAccessGroups": {LLM: [application]}}, {}, "cannot grant cross-resource role"),
            ({"agentgatewayAccessGroups": {MCP: [model]}}, {}, "cannot grant cross-resource role"),
            ({"agentgatewayAccessGroups": {SPEECH: [model]}}, {}, "cannot grant cross-resource role"),
            ({"agentgatewayAccessGroups": {MCP: [application]}}, {}, "cannot grant cross-resource role"),
            ({"agentgatewayAccessGroups": {MCP: [provider]}}, {}, "cannot grant cross-resource role"),
            ({"agentgatewayAccessGroups": {APPLICATION: [model]}}, {}, "cannot grant cross-resource role"),
            ({"agentgatewayAccessGroups": {APPLICATION: [mcp]}}, {}, "cannot grant cross-resource role"),
            ({"agentgatewayAccessGroups": {LLM: ["model:missing:invoke"]}}, {}, "grants undeclared role"),
            ({"agentgatewayAccessGroups": {APPLICATION: ["provider:missing:global-use"]}}, {}, "grants undeclared role"),
            ({"agentgatewayAccessGroups": {LLM: "llm:invoke"}}, {}, "roles must be a list"),
        ]:
            with self.subTest(auth=auth, catalog=catalog_values):
                result = render(CHART, {
                    "authKeycloak": {
                        "agentgatewayClientRoles": ["llm:invoke", model, mcp, application, provider], **auth,
                    },
                    "openrouterCatalog": catalog_values,
                }, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)


if __name__ == "__main__":
    unittest.main()
