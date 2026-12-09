"""Tests for the optional reusable-LTI AuthZ adapter."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from lti_consumer import authz
from lti_consumer.reusable_context import CreationContextPolicy

COURSE_KEY = "course-v1:Org+Course+Run"


class ReusableLtiAuthzAdapterTests(SimpleTestCase):
    """The adapter translates LTI models into AuthZ resource relationships."""

    @staticmethod
    def fake_authz_api(**overrides):
        """Build a mocked AuthZ API mapping for adapter unit tests."""
        def relation(relationship, scope):
            return relationship, scope

        api = {
            "ResourceRef": lambda resource_type, resource_id: (resource_type, resource_id),
            "ResourceScopeRelation": relation,
            "is_resource_allowed": Mock(),
            "is_user_allowed": Mock(),
            "register_resource_relationship_resolver": Mock(),
            "resource_relationship_registry": Mock(),
        }
        api.update(overrides)
        return api

    @patch("lti_consumer.authz._load_authz_api")
    def test_course_resource_resolves_to_course_and_organization_parents(self, load_authz):
        api = self.fake_authz_api()
        load_authz.return_value = api
        configuration = SimpleNamespace(context_type="course", context_key=COURSE_KEY)
        api_model = Mock()
        api_model.objects.get.return_value = configuration

        with patch.object(authz, "ReusableLtiConfiguration", api_model):
            relations = authz.ReusableLtiConfigurationResolver().get_scopes(
                SimpleNamespace(resource_id="passport"),
                authz.MANAGEMENT_PARENT,
            )

        self.assertEqual(
            relations,
            (
                (authz.MANAGEMENT_PARENT, COURSE_KEY),
                (authz.MANAGEMENT_PARENT, "lti-config:Org:*"),
            ),
        )

    @patch("lti_consumer.authz._load_authz_api")
    def test_organization_and_site_resources_resolve_to_their_parent_levels(self, load_authz):
        api = self.fake_authz_api()
        load_authz.return_value = api
        api_model = Mock()
        api_model.objects.get.side_effect = (
            SimpleNamespace(context_type="organization", context_key="MIT"),
            SimpleNamespace(context_type="site", context_key=""),
        )

        with patch.object(authz, "ReusableLtiConfiguration", api_model):
            resolver = authz.ReusableLtiConfigurationResolver()
            organization_relations = resolver.get_scopes(
                SimpleNamespace(resource_id="organization"),
                authz.MANAGEMENT_PARENT,
            )
            site_relations = resolver.get_scopes(
                SimpleNamespace(resource_id="site"),
                authz.MANAGEMENT_PARENT,
            )

        self.assertEqual(
            organization_relations,
            ((authz.MANAGEMENT_PARENT, "lti-config:MIT:*"),),
        )
        self.assertEqual(
            site_relations,
            ((authz.MANAGEMENT_PARENT, "lti-config:*"),),
        )

    @patch("lti_consumer.authz._load_authz_api")
    def test_configuration_management_uses_resource_authorization(self, load_authz):
        api = self.fake_authz_api()
        api["is_resource_allowed"].return_value = True
        load_authz.return_value = api
        actor = SimpleNamespace(username="manager")
        configuration = SimpleNamespace(passport_id="passport")

        self.assertTrue(authz.can_manage_configuration(actor, configuration))
        api["is_resource_allowed"].assert_called_once_with(
            "manager",
            authz.LTI_CONFIG_MANAGE_ACTION,
            ("lti-config", "passport"),
        )

    @patch("lti_consumer.authz._load_authz_api", return_value=None)
    def test_missing_authz_keeps_the_legacy_fallback_available(self, _load_authz):
        actor = SimpleNamespace(username="manager")
        configuration = SimpleNamespace(passport_id="passport")

        self.assertIsNone(authz.can_manage_configuration(actor, configuration))
        self.assertIsNone(authz.can_manage_context(actor, "site", ""))

    @patch("lti_consumer.authz._load_authz_api")
    def test_context_management_checks_lti_manager_and_course_editor_scopes(self, load_authz):
        api = self.fake_authz_api()
        api["is_user_allowed"].side_effect = lambda user, action, scope: (
            action == "courses.edit_course_content" and scope == COURSE_KEY
        )
        load_authz.return_value = api

        self.assertTrue(authz.can_manage_context(SimpleNamespace(username="editor"), "course", COURSE_KEY))
        self.assertEqual(
            api["is_user_allowed"].call_args_list[-1].args,
            ("editor", "courses.edit_course_content", COURSE_KEY),
        )

    @patch("lti_consumer.authz._load_authz_api")
    def test_register_integration_registers_resolver_and_action_mappings(self, load_authz):
        api = self.fake_authz_api()
        load_authz.return_value = api

        self.assertTrue(authz.register_integration())

        api["register_resource_relationship_resolver"].assert_called_once()
        registry = api["resource_relationship_registry"]
        self.assertEqual(registry.register_action_mapping.call_count, 2)
        self.assertEqual(
            registry.register_action_mapping.call_args_list[0].args,
            (
                authz.LTI_CONFIG_RESOURCE_TYPE,
                authz.LTI_CONFIG_MANAGE_ACTION_KEY,
                authz.COURSE_CONTENT_ACTION_KEY,
            ),
        )

    @patch("lti_consumer.plugin.compat.user_can_manage_reusable_configuration", return_value=True)
    def test_policy_uses_authz_for_persisted_configuration_management(self, _authz_decision):
        policy = CreationContextPolicy(
            SimpleNamespace(is_authenticated=True, is_active=True),
        )
        configuration = SimpleNamespace(
            passport_id="passport",
            context_type="organization",
            context_key="org",
        )

        self.assertTrue(policy.can_manage(configuration))
