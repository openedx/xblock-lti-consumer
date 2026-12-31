"""HTTP journeys for the CMS reusable configuration API.

Each journey drives the real APIClient, URLconf, serializers, mutation module,
Creation Context policy, ORM and database. Only edx-platform owned boundaries
are patched: Global Staff, course management, Studio course access and the
organization registry. Semantic rules stay in the service suite and strict wire
allowlists stay in the serializer suite; these journeys keep the HTTP status,
disclosure, ordering, pagination, CSRF, method and rollback contract.
"""
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import Resolver404, resolve, reverse
from django.utils import timezone
from rest_framework.test import APIClient

from lti_consumer.apps import LTIConsumerApp
from lti_consumer.models import ReusableLtiConfiguration
from lti_consumer.plugin.reusable_views import (
    ReusableConfigurationFilterSet,
    ReusableConfigurationViewSet,
    ReusableOrderingFilter,
)
from lti_consumer.reusable import create_reusable_configuration

COURSE_KEY = 'course-v1:Org+Course+Run'
OTHER_COURSE_KEY = 'course-v1:Other+Course+Run'
OTHER_RUN_KEY = 'course-v1:Org+Course+OtherRun'
CMS_URLCONF = 'lti_consumer.tests.unit.plugin.urls_cms'
LMS_URLCONF = 'lti_consumer.tests.unit.plugin.urls_lms'
LIST_PATH = '/api/lti_consumer/v1/configurations/'
CSRF_COOKIE_SECRET = 'a' * 32
STORED_CLIENT_KEY = 'stored-client-key-not-for-the-wire'
STORED_CLIENT_SECRET = 'stored-client-secret-not-for-the-wire'
COPIED_RAW_CONTEXT_KEY = 'legacy-passport-context-key'
COPIED_CLIENT_ID = 'copied-client-id'
COPIED_DEPLOYMENT_ID = 'copied-deployment-id'
LTI11_LAUNCH_URL = 'https://tool.example/launch'
LTI13_LAUNCH_URL = 'https://tool.example/launch'
LTI13_OIDC_URL = 'https://tool.example/oidc'
TOOL_KEYSET_URL = 'https://tool.example/jwks'
TOOL_PUBLIC_KEY = '-----BEGIN PUBLIC KEY----- tool key material'

COMPAT_HELPERS = (
    'get_active_organizations',
    'user_is_global_staff',
    'user_can_manage_course_configurations',
    'get_studio_accessible_course_keys',
    'get_course_display_names',
    'get_course_keys_for_org',
    'get_organization_display_names',
)

LIST_FIELDS = frozenset({
    'config_id', 'name', 'description', 'is_active', 'version', 'context', 'created_at', 'updated_at',
    'can_manage', 'deep_linking_enabled', 'ags_mode', 'nrps_enabled',
})
PRIVACY_FIELDS = frozenset({
    'share_username', 'share_full_name', 'share_email', 'data_sharing_notice', 'require_user_confirmation',
})
DEFAULT_FIELDS = frozenset({
    'display_name', 'enable_grading', 'grade_weight', 'accept_grades_after_due_date', 'open_tool_in',
    'inline_height', 'modal_height', 'modal_width', 'launch_button_text', 'send_extra_parameters',
    'custom_parameters', 'hide_external_tool',
})
DETAIL_FIELDS = LIST_FIELDS | DEFAULT_FIELDS | frozenset({
    'privacy', 'launch_url', 'oidc_url', 'redirect_uris', 'tool_key_mode',
    'tool_key_configured', 'client_id', 'deployment_id', 'deep_linking_launch_url',
})
AUTHORED_DEFAULTS = {
    'display_name': 'Authored default',
    'enable_grading': True,
    'grade_weight': 2.5,
    'accept_grades_after_due_date': False,
    'open_tool_in': 'new_window',
    'inline_height': 900,
    'modal_height': 70,
    'modal_width': 60,
    'launch_button_text': 'Launch it',
    'send_extra_parameters': True,
    'custom_parameters': ['alpha=1', 'beta=2'],
    'hide_external_tool': True,
}
AUTHORED_PRIVACY = {
    'share_username': True,
    'share_full_name': True,
    'share_email': True,
    'data_sharing_notice': 'Hand-written sharing notice',
    'require_user_confirmation': False,
}
AUTHORED_SERVICES = {
    'deep_linking_enabled': False,
    'ags_mode': 'programmatic',
    'nrps_enabled': True,
}


def lti11_payload(context=None, **overrides):
    """Return a minimal LTI 1.1 create payload; overrides replace top-level members."""
    payload = {
        'name': 'Journey tool',
        'version': 'lti_1p1',
        'context': context if context is not None else {'type': 'course', 'key': COURSE_KEY},
        'lti_1p1': {'launch_url': LTI11_LAUNCH_URL},
    }
    payload.update(overrides)
    return payload


def lti13_payload(context=None, **overrides):
    """Return a minimal LTI 1.3 create payload; overrides replace top-level members."""
    payload = {
        'name': 'Journey tool',
        'version': 'lti_1p3',
        'context': context if context is not None else {'type': 'site'},
        'lti_1p3': {
            'launch_url': LTI13_LAUNCH_URL,
            'oidc_url': LTI13_OIDC_URL,
            'tool_key_mode': 'keyset_url',
            'tool_keyset_url': TOOL_KEYSET_URL,
        },
    }
    payload.update(overrides)
    return payload


def configuration_row(
    name,
    context_type='course',
    context_key=COURSE_KEY,
    description='',
    is_active=True,
):
    """Insert one catalog row directly; list journeys need no service write."""
    return ReusableLtiConfiguration.objects.create(
        name=name,
        description=description,
        is_active=is_active,
        version='lti_1p1',
        context_type=context_type,
        context_key=context_key,
        lti_1p1_launch_url=LTI11_LAUNCH_URL,
    )


def converted_row(**overrides):
    """Create an unassigned row with a stored raw context key and an optional version.

    The raw key must never reach the wire, and assigning a context or version is a
    one-time operation.
    """
    values = {
        'name': 'Copied passport',
        'version': None,
        'context_type': None,
        'context_key': COPIED_RAW_CONTEXT_KEY,
        'lti_1p3_client_id': COPIED_CLIENT_ID,
        'lti_1p3_deployment_id': COPIED_DEPLOYMENT_ID,
        'lti_1p3_oidc_url': LTI13_OIDC_URL,
        'lti_1p3_redirect_uris': ['https://tool.example/redirect'],
        'lti_1p3_tool_keyset_url': TOOL_KEYSET_URL,
    }
    values.update(overrides)
    return ReusableLtiConfiguration.objects.create(**values)


class PlatformBoundaryMixin:
    """Patch only the platform adapters; the real policy, service and ORM run.

    Global Staff, course management, Studio course access and the organization
    registry are stubbed as platform facts. The real policy still performs
    eligibility, shaping, normalization, visibility and manage authority.
    """

    def setUp(self):
        super().setUp()
        user_model = get_user_model()
        self.staff = user_model.objects.create_user(username='global-staff', is_staff=True)
        self.manager = user_model.objects.create_user(username='course-manager')
        self.viewer = user_model.objects.create_user(username='viewer')
        self.inactive = user_model.objects.create_user(username='inactive', is_active=False)
        self.course_managers = {self.manager.username}
        self.accessible_keys = {
            self.manager.username: [COURSE_KEY],
            self.viewer.username: [COURSE_KEY],
        }
        self.platform = {}
        for name in COMPAT_HELPERS:
            patcher = patch(f'lti_consumer.plugin.compat.{name}', autospec=True)
            self.platform[name] = patcher.start()
            self.addCleanup(patcher.stop)
        self.platform['user_is_global_staff'].side_effect = (
            lambda user: bool(getattr(user, 'is_staff', False))
        )
        self.platform['user_can_manage_course_configurations'].side_effect = self._can_manage_course
        self.platform['get_studio_accessible_course_keys'].side_effect = self._accessible_course_keys
        self.platform['get_active_organizations'].return_value = [{'short_name': 'SomeOrg'}]
        self.course_display_names = {}
        self.platform['get_course_display_names'].side_effect = self._course_display_names_for_keys
        self.org_course_keys = {}
        self.platform['get_course_keys_for_org'].side_effect = self._course_keys_for_org
        self.organization_display_names = {}
        self.platform['get_organization_display_names'].side_effect = self._organization_names_for_keys
        self.client = APIClient()

    def _course_display_names_for_keys(self, course_keys):
        """Return configured display names for the keys the endpoint is allowed to enrich."""
        return {
            str(course_key): self.course_display_names[str(course_key)]
            for course_key in course_keys
            if str(course_key) in self.course_display_names
        }

    def stub_course_display_name(self, course_key, display_name):
        """Register one course display-name stub used by context-name tests."""
        self.course_display_names[str(course_key)] = display_name

    def _course_keys_for_org(self, org):
        """Return configured overview course keys for an organization."""
        return self.org_course_keys.get(org.lower(), [])

    def stub_org_courses(self, org, *course_keys):
        """Register CourseOverview ids belonging to one organization."""
        self.org_course_keys[org.lower()] = list(course_keys)

    def _organization_names_for_keys(self, organization_keys):
        """Return configured organization display names for requested normalized keys."""
        return {
            key: self.organization_display_names[key]
            for key in organization_keys
            if key in self.organization_display_names
        }

    def stub_organization_display_name(self, short_name, name):
        """Register one untrimmed organization display name."""
        self.organization_display_names[short_name.lower()] = name

    def _can_manage_course(self, user, course_key):
        """Return whether this actor is a course manager of the journey course."""
        return getattr(user, 'username', None) in self.course_managers and str(course_key) == COURSE_KEY

    def _accessible_course_keys(self, user):
        """Return the Studio-accessible course keys stubbed for this actor."""
        return self.accessible_keys.get(getattr(user, 'username', None), [])

    def login(self, user=None):
        """Authenticate the shared client with a real session."""
        self.client.force_login(user or self.staff)

    def detail_path(self, configuration):
        """Return the wire detail path of one configuration."""
        return f'{LIST_PATH}{configuration.passport_id}/'

    def create_configuration(self, name='Fixture tool', context=None, version='lti_1p1', **overrides):
        """Persist a configuration through the real service for read and update journeys."""
        if version == 'lti_1p1':
            data = {
                'name': name,
                'version': version,
                'context': context if context is not None else {'type': 'course', 'key': COURSE_KEY},
                'lti_1p1': {
                    'launch_url': LTI11_LAUNCH_URL,
                    'client_key': STORED_CLIENT_KEY,
                    'client_secret': STORED_CLIENT_SECRET,
                },
            }
        else:
            data = {
                'name': name,
                'version': version,
                'context': context if context is not None else {'type': 'site'},
                'lti_1p3': {
                    'launch_url': LTI13_LAUNCH_URL,
                    'oidc_url': LTI13_OIDC_URL,
                    'tool_key_mode': 'keyset_url',
                    'tool_keyset_url': TOOL_KEYSET_URL,
                },
            }
        for key, value in overrides.items():
            if isinstance(value, dict) and isinstance(data.get(key), dict):
                data[key].update(value)
            else:
                data[key] = value
        return create_reusable_configuration(self.staff, data).configuration

    def bulk_course_configurations(self, count, name_format='Tool {index:03d}'):
        """Insert many course configurations directly; list journeys need no service write."""
        return ReusableLtiConfiguration.objects.bulk_create([
            ReusableLtiConfiguration(
                name=name_format.format(index=index),
                version='lti_1p1',
                context_type='course',
                context_key=COURSE_KEY,
                lti_1p1_launch_url=LTI11_LAUNCH_URL,
            )
            for index in range(count)
        ])

    def assert_cache_no_store(self, response):
        """Assert the management response must never be cached."""
        self.assertEqual(response['Cache-Control'], 'no-store', response.content)

    def assert_field_error(self, response, field):
        """Assert a 400 whose body addresses one dotted wire member."""
        self.assertEqual(response.status_code, 400, response.content)
        node = response.json()
        for part in field.split('.'):
            self.assertIsInstance(node, dict, response.content)
            self.assertIn(part, node, response.content)
            node = node[part]
        self.assertTrue(node, f'no message addressed to {field}: {response.content!r}')

    def assert_detail_shape(self, body, expected=None):
        """Assert the allowlisted detail members and privacy rendering."""
        self.assertEqual(set(body), DETAIL_FIELDS if expected is None else expected)
        self.assertEqual(set(body['privacy']), PRIVACY_FIELDS)

    def assert_secrets_absent(self, response, *values):
        """Assert no stored secret appears in the wire response."""
        content = response.content.decode()
        for value in values:
            self.assertNotIn(value, content)


@override_settings(ROOT_URLCONF=CMS_URLCONF)
class ReusableApiTestCase(PlatformBoundaryMixin, TestCase):
    """CMS-mounted API journeys sharing the patched platform boundaries."""


class CreateJourneyTests(ReusableApiTestCase):
    """Create journeys: one-time credentials, rendered metadata and refusals."""

    def test_lti_1p1_create_discloses_credentials_once(self):
        self.stub_course_display_name(COURSE_KEY, 'Created course')
        self.login(self.manager)
        response = self.client.post(LIST_PATH, lti11_payload(
            name='  Created tool  ',
            privacy=AUTHORED_PRIVACY,
            defaults=AUTHORED_DEFAULTS,
            services=AUTHORED_SERVICES,
        ), format='json')

        self.assertEqual(response.status_code, 201, response.content)
        self.assert_cache_no_store(response)
        body = response.json()
        self.assert_detail_shape(body, DETAIL_FIELDS | {'one_time_credentials'})
        credentials = body['one_time_credentials']
        self.assertEqual(set(credentials), {'client_key', 'client_secret'})
        self.assertTrue(credentials['client_key'] and credentials['client_secret'])
        self.assertEqual(body['name'], 'Created tool')
        self.assertEqual(body['context'], {'type': 'course', 'key': COURSE_KEY})
        self.platform['get_course_display_names'].assert_not_called()
        self.assertEqual(body['description'], '')
        self.assertTrue(body['is_active'])
        self.assertEqual(body['launch_url'], LTI11_LAUNCH_URL)
        self.assertTrue(body['can_manage'])
        self.assertEqual(body['privacy'], AUTHORED_PRIVACY)
        for key, value in {**AUTHORED_DEFAULTS, **AUTHORED_SERVICES}.items():
            self.assertEqual(body[key], value, key)

        configuration = ReusableLtiConfiguration.objects.get(passport_id=body['config_id'])
        for field, value in (
            ('display_name', AUTHORED_DEFAULTS['display_name']),
            ('custom_parameters', AUTHORED_DEFAULTS['custom_parameters']),
            ('hide_external_tool', True),
            ('pii_share_email', True),
            ('data_sharing_notice', AUTHORED_PRIVACY['data_sharing_notice']),
            ('lti_advantage_ags_mode', 'programmatic'),
            ('lti_advantage_enable_nrps', True),
        ):
            self.assertEqual(getattr(configuration, field), value, field)
        self.assertEqual(configuration.lti_1p1_client_key, credentials['client_key'])
        self.assertEqual(configuration.lti_1p1_client_secret, credentials['client_secret'])
        # The generated secret appears exactly once, inside one_time_credentials.
        self.assertEqual(response.content.decode().count(credentials['client_secret']), 1)
        self.assertEqual(response.content.decode().count('one_time_credentials'), 1)

        detail = self.client.get(self.detail_path(configuration))
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertEqual(detail.json()['context'], {
            'type': 'course', 'key': COURSE_KEY, 'name': 'Created course',
        })
        self.platform['get_course_display_names'].assert_called_once_with({COURSE_KEY})
        self.assertNotIn('one_time_credentials', detail.json())
        self.assert_secrets_absent(detail, credentials['client_key'], credentials['client_secret'])

        updated = self.client.patch(self.detail_path(configuration), {'name': 'Renamed'}, format='json')
        self.assertEqual(updated.status_code, 200, updated.content)
        self.assertEqual(updated.json()['context'], {'type': 'course', 'key': COURSE_KEY})
        self.platform['get_course_display_names'].assert_called_once_with({COURSE_KEY})
        self.assertNotIn('one_time_credentials', updated.json())
        self.assert_secrets_absent(updated, credentials['client_key'], credentials['client_secret'])

    def test_lti_1p3_create_keeps_platform_key_secret(self):
        self.login(self.staff)
        response = self.client.post(LIST_PATH, lti13_payload(name='Tool 1.3'), format='json')

        self.assertEqual(response.status_code, 201, response.content)
        self.assert_cache_no_store(response)
        body = response.json()
        self.assert_detail_shape(body)
        self.assertNotIn('one_time_credentials', body)
        self.assertEqual(body['version'], 'lti_1p3')
        self.assertEqual(body['tool_key_mode'], 'keyset_url')
        self.assertTrue(body['tool_key_configured'])
        self.assertTrue(body['client_id'])
        self.assertTrue(body['deployment_id'])
        self.assertEqual(body['redirect_uris'], [])
        self.assertEqual(body['oidc_url'], LTI13_OIDC_URL)

        configuration = ReusableLtiConfiguration.objects.get(passport_id=body['config_id'])
        self.assertTrue(configuration.lti_1p3_internal_private_key)
        self.assert_secrets_absent(
            response,
            configuration.lti_1p3_internal_private_key,
            configuration.lti_1p3_internal_public_jwk,
            TOOL_KEYSET_URL,
        )

    def test_create_refusals_write_nothing_and_stay_non_disclosing(self):
        self.login(self.viewer)
        forbidden = self.client.post(LIST_PATH, lti11_payload(name='Denied tool'), format='json')
        self.assertEqual(forbidden.status_code, 403, forbidden.content)
        # The framework detail replaces the empty body; the module's rule text stays off the wire.
        self.assertEqual(set(forbidden.json()), {'detail'})
        self.assertNotIn('manage configurations', forbidden.content.decode())
        self.assert_cache_no_store(forbidden)

        self.login(self.staff)
        read_only = self.client.post(LIST_PATH, lti11_payload(is_active=True), format='json')
        self.assert_field_error(read_only, 'is_active')
        self.assert_cache_no_store(read_only)

        nested_unknown = self.client.post(
            LIST_PATH,
            lti11_payload(**{'lti_1p1': {'launch_url': LTI11_LAUNCH_URL, 'id_token': 'smuggled'}}),
            format='json',
        )
        self.assert_field_error(nested_unknown, 'lti_1p1.id_token')
        self.assert_cache_no_store(nested_unknown)

        incomplete = self.client.post(
            LIST_PATH,
            lti13_payload(**{'lti_1p3': {'launch_url': LTI13_LAUNCH_URL, 'oidc_url': LTI13_OIDC_URL}}),
            format='json',
        )
        self.assert_field_error(incomplete, 'lti_1p3.tool_key_mode')
        self.assert_cache_no_store(incomplete)
        self.assertEqual(ReusableLtiConfiguration.objects.count(), 0)


class ListJourneyTests(ReusableApiTestCase):
    """List journeys: allowlisted rows, scope, pagination, ordering and filters."""

    @override_settings(PLATFORM_NAME='  Platform Name  ')
    def test_list_rows_are_allowlisted_and_expose_context_metadata(self):
        self.stub_course_display_name(COURSE_KEY, '  Visible course name  ')
        self.stub_course_display_name(OTHER_COURSE_KEY, ' Hidden course name ')
        self.stub_organization_display_name('Org', ' Organization One ')
        self.stub_organization_display_name('Other', ' Other Organization ')
        course_app = configuration_row(
            'Course app', description='Course description', is_active=False,
        )
        org_app = configuration_row(
            'Org app', context_type='organization', context_key='org',
            description='Org description',
        )
        site_app = configuration_row('Site app', context_type='site', context_key='')
        hidden_course = configuration_row('Hidden course app', context_key=OTHER_COURSE_KEY)
        hidden_org = configuration_row('Hidden org app', context_type='organization', context_key='other')
        self.login(self.viewer)

        response = self.client.get(LIST_PATH)
        self.assertEqual(response.status_code, 200, response.content)
        self.assert_cache_no_store(response)
        body = response.json()
        self.assertEqual(
            set(body),
            {'count', 'next', 'previous', 'num_pages', 'current_page', 'start', 'results'},
        )
        self.assertEqual(body['count'], 3)
        self.assertEqual(
            {row['config_id'] for row in body['results']},
            {str(course_app.passport_id), str(org_app.passport_id), str(site_app.passport_id)},
        )
        rows = {row['name']: row for row in body['results']}
        self.assertEqual(set(rows), {'Course app', 'Org app', 'Site app'})
        for row in rows.values():
            self.assertEqual(set(row), LIST_FIELDS)
            self.assertFalse(row['can_manage'])
        self.assertEqual(rows['Course app']['description'], 'Course description')
        self.assertFalse(rows['Course app']['is_active'])
        self.assertEqual(rows['Course app']['context'], {
            'type': 'course', 'key': COURSE_KEY, 'name': 'Visible course name',
        })
        self.assertEqual(rows['Org app']['description'], 'Org description')
        self.assertTrue(rows['Org app']['is_active'])
        self.assertEqual(rows['Org app']['context'], {
            'type': 'organization', 'key': 'org', 'name': 'Organization One',
        })
        self.assertEqual(rows['Site app']['context'], {
            'type': 'site', 'name': settings.PLATFORM_NAME.strip(),
        })
        for hidden in (hidden_course, hidden_org):
            self.assertNotIn(str(hidden.passport_id), response.content.decode())
        self.assertNotIn('Hidden course name', response.content.decode())
        self.assertNotIn('Other Organization', response.content.decode())
        self.assert_secrets_absent(response, STORED_CLIENT_KEY, STORED_CLIENT_SECRET)
        self.platform['get_course_display_names'].assert_called_once_with({COURSE_KEY})
        self.platform['get_organization_display_names'].assert_called_once_with({'org'})
        self.platform['get_active_organizations'].assert_not_called()

        detail = self.client.get(self.detail_path(course_app))
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertEqual(detail.json()['description'], 'Course description')
        self.assertFalse(detail.json()['is_active'])
        self.assertEqual(detail.json()['context']['name'], 'Visible course name')

        with override_settings(PLATFORM_NAME='   '):
            blank_site = self.client.get(LIST_PATH).json()
        self.assertEqual(
            next(row['context'] for row in blank_site['results'] if row['name'] == 'Site app'),
            {'type': 'site'},
        )

    def test_list_pagination_bounds_page_size_cap_and_page_errors(self):
        self.bulk_course_configurations(105)
        self.login(self.staff)

        first = self.client.get(LIST_PATH)
        self.assertEqual(first.status_code, 200, first.content)
        self.assert_cache_no_store(first)
        body = first.json()
        self.assertEqual(body['count'], 105)
        self.assertEqual(len(body['results']), 20)
        self.assertEqual((body['num_pages'], body['current_page'], body['start']), (6, 1, 0))
        self.assertIsNotNone(body['next'])
        self.assertIsNone(body['previous'])
        self.assertEqual(body['results'][0]['name'], 'Tool 000')

        second = self.client.get(LIST_PATH, {'page': 2}).json()
        self.assertEqual(len(second['results']), 20)
        self.assertEqual((second['current_page'], second['start']), (2, 20))
        self.assertIsNotNone(second['previous'])
        self.assertEqual(second['results'][0]['name'], 'Tool 020')

        last = self.client.get(LIST_PATH, {'page': 6}).json()
        self.assertEqual(len(last['results']), 5)
        self.assertIsNone(last['next'])

        small = self.client.get(LIST_PATH, {'page_size': 5})
        self.assertEqual(len(small.json()['results']), 5)

        capped = self.client.get(LIST_PATH, {'page_size': 100})
        self.assert_cache_no_store(capped)
        self.assertEqual(len(capped.json()['results']), 100)
        self.assertIsNotNone(capped.json()['next'])

        over_max = self.client.get(LIST_PATH, {'page_size': 500})
        self.assert_cache_no_store(over_max)
        self.assertEqual(len(over_max.json()['results']), 100)

        invalid_page = self.client.get(LIST_PATH, {'page': 'not-a-number'})
        self.assertEqual(invalid_page.status_code, 404, invalid_page.content)
        self.assert_cache_no_store(invalid_page)

        past_end = self.client.get(LIST_PATH, {'page': 99})
        self.assertEqual(past_end.status_code, 404, past_end.content)
        self.assert_cache_no_store(past_end)

    def test_list_ordering_breaks_ties_by_primary_key_across_pages(self):
        tied_rows = [configuration_row(name='Twin') for _ in range(4)]
        first = configuration_row(name='Aaa first')
        timestamp = timezone.now() - timedelta(days=1)
        ReusableLtiConfiguration.objects.filter(
            pk__in=[first.pk] + [row.pk for row in tied_rows],
        ).update(created_at=timestamp, updated_at=timestamp)
        self.login(self.staff)

        ordering_filter = ReusableOrderingFilter()
        view = ReusableConfigurationViewSet()
        queryset = ReusableLtiConfiguration.objects.none()
        for ordering in ('-name', '-created_at', '-updated_at'):
            with self.subTest(ordering=ordering):
                request = SimpleNamespace(query_params={'ordering': ordering})
                self.assertEqual(
                    list(ordering_filter.get_ordering(request, queryset, view)),
                    [ordering, 'pk'],
                )

        results = self.client.get(LIST_PATH).json()['results']
        self.assertEqual([row['name'] for row in results], ['Aaa first'] + ['Twin'] * 4)
        self.assertEqual(
            [row['config_id'] for row in results[1:]],
            [str(row.passport_id) for row in tied_rows],
        )
        reversed_results = self.client.get(LIST_PATH, {'ordering': '-name'}).json()['results']
        self.assertEqual([row['name'] for row in reversed_results], ['Twin'] * 4 + ['Aaa first'])
        self.assertEqual(
            [row['config_id'] for row in reversed_results[:4]],
            [str(row.passport_id) for row in tied_rows],
        )
        ignored = self.client.get(LIST_PATH, {'ordering': 'not_a_model_field'}).json()['results']
        self.assertEqual([row['name'] for row in ignored], ['Aaa first'] + ['Twin'] * 4)

        for field in ('created_at', 'updated_at'):
            with self.subTest(field=field):
                seen = []
                for page in (1, 2, 3):
                    body = self.client.get(
                        LIST_PATH,
                        {'ordering': f'-{field}', 'page_size': 2, 'page': page},
                    ).json()
                    seen.extend(row['config_id'] for row in body['results'])
                ordered_rows = sorted([first, *tied_rows], key=lambda row: row.pk)
                self.assertEqual(seen, [str(row.passport_id) for row in ordered_rows])

    def test_list_filters_search_status_and_error_paths(self):
        configuration_row('Alpha app', description='beta description')
        beta = configuration_row('Beta app', description='alpha body', is_active=False)
        configuration_row('Gamma app', description='unrelated')
        configuration_row('Org app', context_type='organization', context_key='SomeOrg')
        configuration_row('Site app', context_type='site', context_key='')
        ReusableLtiConfiguration.objects.filter(pk=beta.pk).update(version='lti_1p3')
        self.login(self.staff)

        everything = self.client.get(LIST_PATH).json()
        self.assertEqual(everything['count'], 5)
        self.assertTrue(all(row['can_manage'] is True for row in everything['results']))
        filter_cases = (
            ('ignored unknown', {'nonsense': 'ignored'}, 5, None),
            ('context_type', {'context_type': 'organization'}, 1, {'Org app'}),
            ('search name', {'search': 'alpha'}, 2, {'Alpha app', 'Beta app'}),
            ('search description', {'search': 'BETA'}, 2, {'Alpha app', 'Beta app'}),
            ('version', {'version': 'lti_1p3'}, 1, {'Beta app'}),
            ('unknown version', {'version': 'lti_9p9'}, 0, set()),
            ('course applicability', {'course_key': COURSE_KEY}, 4, {
                'Alpha app', 'Beta app', 'Gamma app', 'Site app',
            }),
            ('active status', {'status': 'active'}, 4, {
                'Alpha app', 'Gamma app', 'Org app', 'Site app',
            }),
            ('inactive status', {'status': 'inactive'}, 1, {'Beta app'}),
            ('combined filters', {'search': 'alpha', 'status': 'inactive'}, 1, {'Beta app'}),
            ('blank search', {'search': ''}, 5, None),
            ('blank version', {'version': ''}, 5, None),
            ('blank status', {'status': ''}, 5, None),
        )
        for label, params, expected_count, expected_names in filter_cases:
            with self.subTest(label=label):
                response = self.client.get(LIST_PATH, params)
                self.assertEqual(response.status_code, 200, response.content)
                body = response.json()
                self.assertEqual(body['count'], expected_count)
                if expected_names is not None:
                    self.assertEqual({row['name'] for row in body['results']}, expected_names)
        paged = self.client.get(LIST_PATH, {'status': 'active', 'page_size': 2}).json()
        self.assertEqual((paged['count'], paged['num_pages'], len(paged['results'])), (4, 2, 2))
        self.assertTrue(all(row['is_active'] for row in paged['results']))

        invalid_cases = (
            ({'course_key': 'not-a-course-key'}, 'course_key'),
            ({'context_type': 'planet'}, 'context_type'),
            ({'context_type': ''}, 'context_type'),
            ({'context_type': 'planet', 'course_key': 'not-a-course-key'}, 'context_type'),
            ({'status': 'archived'}, 'status'),
            ({'status': '   '}, 'status'),
        )
        for params, field in invalid_cases:
            with self.subTest(invalid=params):
                response = self.client.get(LIST_PATH, params)
                self.assert_field_error(response, field)
                self.assert_cache_no_store(response)
                if field == 'context_type' and 'course_key' in params:
                    self.assertEqual(set(response.json()), {'context_type'})

        self.login(self.viewer)
        self.accessible_keys[self.viewer.username] = []
        lost_access = self.client.get(LIST_PATH)
        self.assertEqual(lost_access.status_code, 200, lost_access.content)
        self.assertEqual(lost_access.json()['count'], 0)

    def test_org_filter_scope_intersection_and_validation(self):
        configuration_row('Selected run')
        configuration_row('Same org other run', context_key=OTHER_RUN_KEY)
        configuration_row('Other org run', context_key=OTHER_COURSE_KEY)
        configuration_row('Org app', context_type='organization', context_key='org')
        configuration_row('Other org app', context_type='organization', context_key='other')
        configuration_row('Empty org app', context_type='organization', context_key='emptyorg')
        configuration_row('Site app', context_type='site', context_key='')
        converted_row(name='Unassigned tool')
        self.stub_org_courses('Org', COURSE_KEY, OTHER_RUN_KEY)
        self.stub_org_courses('Other', OTHER_COURSE_KEY)
        self.login(self.staff)

        everything = self.client.get(LIST_PATH).json()
        self.assertEqual(everything['count'], 8)
        cases = (
            ({'course_key': COURSE_KEY}, {'Selected run', 'Org app', 'Site app'}),
            ({'org': 'Org'}, {'Selected run', 'Same org other run', 'Org app'}),
            ({'org': 'org'}, {'Selected run', 'Same org other run', 'Org app'}),
            ({'org': 'ORG'}, {'Selected run', 'Same org other run', 'Org app'}),
            ({'course_key': COURSE_KEY, 'org': 'Org'}, {'Selected run', 'Org app'}),
            ({'context_type': 'course'}, {'Selected run', 'Same org other run', 'Other org run'}),
            ({'context_type': 'course', 'org': 'Org'}, {'Selected run', 'Same org other run'}),
            ({'context_type': 'organization', 'org': 'Org'}, {'Org app'}),
            ({'org': 'EmptyOrg'}, {'Empty org app'}),
        )
        for params, expected in cases:
            with self.subTest(params=params):
                body = self.client.get(LIST_PATH, params).json()
                self.assertEqual({row['name'] for row in body['results']}, expected)
        self.assertEqual(
            self.client.get(LIST_PATH, {'context_type': 'site', 'org': 'Org'}).json()['count'],
            0,
        )

        self.platform['get_course_keys_for_org'].reset_mock()
        for value in ('', '   '):
            with self.subTest(empty_org=value):
                response = self.client.get(LIST_PATH, {'org': value})
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(response.json()['count'], everything['count'])
        too_long = self.client.get(LIST_PATH, {'org': 'x' * 256})
        self.assert_field_error(too_long, 'org')
        self.assert_cache_no_store(too_long)
        self.platform['get_course_keys_for_org'].assert_not_called()
        unknown = self.client.get(LIST_PATH, {'org': 'Unknown'})
        self.assertEqual(unknown.status_code, 200, unknown.content)
        self.assertEqual(unknown.json()['count'], 0)
        self.platform['get_course_keys_for_org'].assert_called_once_with('Unknown')

        self.login(self.viewer)
        viewer_cases = (
            ({}, {'Selected run', 'Org app', 'Site app'}),
            ({'course_key': COURSE_KEY}, {'Selected run', 'Org app', 'Site app'}),
            ({'org': 'Org'}, {'Selected run', 'Org app'}),
        )
        for params, expected in viewer_cases:
            with self.subTest(viewer_params=params):
                body = self.client.get(LIST_PATH, params).json()
                self.assertEqual({row['name'] for row in body['results']}, expected)
        self.assertEqual(self.client.get(LIST_PATH, {'org': 'Other'}).json()['count'], 0)

    def test_org_filter_permissions_pagination_and_empty_scope(self):
        org_rows = [configuration_row(f'Org tool {index:02d}') for index in range(25)]
        org_level = configuration_row('Org-level tool', context_type='organization', context_key='org')
        same_run = configuration_row('Same org other run', context_key=OTHER_RUN_KEY)
        configuration_row('Other org run', context_key=OTHER_COURSE_KEY)
        configuration_row('Other org-level tool', context_type='organization', context_key='other')
        configuration_row('Site tool', context_type='site', context_key='')
        converted_row(name='Unassigned tool')
        self.stub_org_courses('Org', COURSE_KEY, OTHER_RUN_KEY)
        self.stub_org_courses('Other', OTHER_COURSE_KEY)
        self.accessible_keys[self.viewer.username] = [COURSE_KEY, OTHER_RUN_KEY]
        self.login(self.viewer)

        first = self.client.get(LIST_PATH, {'org': 'Org'})
        self.assertEqual(first.status_code, 200, first.content)
        self.assert_cache_no_store(first)
        body = first.json()
        self.assertEqual(body['count'], 27)
        self.assertEqual(len(body['results']), 20)
        self.assertEqual((body['num_pages'], body['current_page'], body['start']), (2, 1, 0))
        self.assertIsNotNone(body['next'])
        self.assertIsNone(body['previous'])
        second = self.client.get(LIST_PATH, {'org': 'Org', 'page': 2}).json()
        self.assertEqual(len(second['results']), 7)
        self.assertIsNone(second['next'])
        expected_ids = {str(row.passport_id) for row in [*org_rows, org_level, same_run]}
        self.assertEqual(
            {row['config_id'] for row in body['results'] + second['results']},
            expected_ids,
        )
        self.assertEqual(
            self.client.get(LIST_PATH, {'org': 'Other'}).json()['count'],
            0,
        )

        self.login(self.staff)
        other = self.client.get(LIST_PATH, {'org': 'Other'}).json()
        self.assertEqual(
            {row['name'] for row in other['results']},
            {'Other org run', 'Other org-level tool'},
        )

        self.platform['get_course_keys_for_org'].reset_mock()
        self.login(self.viewer)
        self.accessible_keys[self.viewer.username] = []
        no_scope = self.client.get(LIST_PATH, {'org': 'Org'})
        self.assertEqual(no_scope.status_code, 200, no_scope.content)
        self.assertEqual(no_scope.json()['count'], 0)
        self.platform['get_course_keys_for_org'].assert_not_called()

    def test_org_filter_uses_lazy_subquery_and_excludes_orphans(self):
        configuration_row('Listed course')
        configuration_row('Orphan course', context_key=OTHER_RUN_KEY)
        configuration_row('Org app', context_type='organization', context_key='org')
        configuration_row('Site app', context_type='site', context_key='')
        converted_row(name='Overview marker', context_key=COURSE_KEY)
        overview_keys = ReusableLtiConfiguration.objects.filter(
            context_type=None, context_key__in=[COURSE_KEY, OTHER_RUN_KEY],
        ).values_list('context_key', flat=True)
        queryset = ReusableLtiConfiguration.objects.exclude(context_type=None)
        with patch(
            'lti_consumer.plugin.compat.get_course_keys_for_org', return_value=overview_keys,
        ) as get_keys:
            with self.assertNumQueries(1):
                filtered = ReusableConfigurationFilterSet({'org': 'Org'}, queryset=queryset).qs
                names = set(filtered.values_list('name', flat=True))
            self.assertEqual(names, {'Listed course', 'Org app'})
        get_keys.assert_called_once_with('Org')


class DetailAndPatchJourneyTests(ReusableApiTestCase):
    """Detail and PATCH journeys: rendering, merging and immutability."""

    def test_detail_renders_privacy_and_defaults(self):
        configuration = self.create_configuration(
            name='Everything tool',
            version='lti_1p3',
            services={
                'deep_linking_enabled': True,
                'deep_linking_launch_url': 'https://tool.example/deep-link',
                'ags_mode': 'programmatic',
                'nrps_enabled': True,
            },
            defaults=AUTHORED_DEFAULTS,
            privacy=AUTHORED_PRIVACY,
        )
        self.login(self.staff)

        response = self.client.get(self.detail_path(configuration))

        self.assertEqual(response.status_code, 200, response.content)
        self.assert_cache_no_store(response)
        body = response.json()
        self.assert_detail_shape(body)
        self.assertIs(body['can_manage'], True)
        for field in DEFAULT_FIELDS:
            self.assertEqual(body[field], AUTHORED_DEFAULTS[field], field)
        self.assertEqual(body['privacy'], AUTHORED_PRIVACY)
        self.assertTrue(body['deep_linking_enabled'])
        self.assertEqual(body['deep_linking_launch_url'], 'https://tool.example/deep-link')
        self.assertEqual(body['ags_mode'], 'programmatic')
        self.assertTrue(body['nrps_enabled'])
        self.assertTrue(body['tool_key_configured'])
        self.assertEqual(body['tool_key_mode'], 'keyset_url')
        self.assertEqual(body['redirect_uris'], [])
        for forbidden in ('pii_', 'lti_1p3_', 'client_secret', 'private_key'):
            self.assertNotIn(forbidden, response.content.decode())
        self.assert_secrets_absent(response, TOOL_KEYSET_URL, TOOL_PUBLIC_KEY)

    def test_lti_1p1_detail_gates_lti_1p3_metadata(self):
        configuration = self.create_configuration(name='One one')
        ReusableLtiConfiguration.objects.filter(pk=configuration.pk).update(
            lti_1p3_oidc_url=LTI13_OIDC_URL,
            lti_1p3_client_id='stray-client',
            lti_1p3_deployment_id='stray-deployment',
            lti_1p3_redirect_uris=['https://tool.example/cb'],
            lti_1p3_tool_keyset_url=TOOL_KEYSET_URL,
        )
        self.login(self.staff)

        response = self.client.get(self.detail_path(configuration))

        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assert_detail_shape(body)
        self.assertEqual(body['launch_url'], LTI11_LAUNCH_URL)
        self.assertIsNone(body['oidc_url'])
        self.assertIsNone(body['client_id'])
        self.assertIsNone(body['deployment_id'])
        self.assertEqual(body['redirect_uris'], [])
        self.assertFalse(body['tool_key_configured'])
        self.assert_secrets_absent(response, STORED_CLIENT_KEY, STORED_CLIENT_SECRET)

    def test_patch_updates_ordinary_settings_and_preserves_identity(self):
        configuration = self.create_configuration(
            name='Before',
            version='lti_1p3',
            services={'ags_mode': 'declarative', 'nrps_enabled': True},
            defaults={'display_name': 'Before default', 'grade_weight': 2.0, 'hide_external_tool': True},
            privacy=AUTHORED_PRIVACY,
        )
        identity = {
            field: getattr(configuration, field)
            for field in (
                'passport_id', 'version', 'context_type', 'context_key',
                'lti_1p3_client_id', 'lti_1p3_deployment_id', 'lti_1p3_tool_keyset_url', 'created_at',
            )
        }
        self.login(self.staff)

        with patch.object(
            ReusableLtiConfiguration, 'generate_lti_1p3_keys_if_missing',
            side_effect=AssertionError('patch generated platform keys'),
        ):
            response = self.client.patch(self.detail_path(configuration), {
                'name': 'After',
                'description': 'Updated description',
                'lti_1p3': {'launch_url': 'https://tool.example/launch-2'},
                'services': {'ags_mode': 'programmatic'},
                'defaults': {'display_name': 'After default', 'inline_height': 1200},
                'privacy': {'share_email': False, 'require_user_confirmation': True},
            }, format='json')

        self.assertEqual(response.status_code, 200, response.content)
        self.assert_cache_no_store(response)
        body = response.json()
        self.assert_detail_shape(body)
        self.assertNotIn('one_time_credentials', body)
        self.assertEqual(body['context'], {'type': 'site'})
        self.platform['get_course_display_names'].assert_not_called()
        self.assertEqual(body['name'], 'After')
        self.assertEqual(body['description'], 'Updated description')
        self.assertEqual(body['launch_url'], 'https://tool.example/launch-2')
        self.assertEqual(body['ags_mode'], 'programmatic')
        self.assertTrue(body['nrps_enabled'])
        self.assertEqual(body['display_name'], 'After default')
        self.assertEqual(body['inline_height'], 1200)
        self.assertEqual(body['grade_weight'], 2.0)
        self.assertTrue(body['hide_external_tool'])
        self.assertEqual(body['privacy'], {
            'share_username': True,
            'share_full_name': True,
            'share_email': False,
            'data_sharing_notice': 'Hand-written sharing notice',
            'require_user_confirmation': True,
        })

        configuration.refresh_from_db()
        for field, value in identity.items():
            self.assertEqual(getattr(configuration, field), value, field)
        self.assertIsNone(configuration.lti_1p1_client_key)

    def test_patch_updates_lti_1p1_launch_url_and_keeps_credentials(self):
        configuration = self.create_configuration(name='One one')
        self.login(self.staff)

        response = self.client.patch(self.detail_path(configuration), {
            'name': 'One one renamed',
            'lti_1p1': {'launch_url': 'https://tool.example/launch-2'},
        }, format='json')

        self.assertEqual(response.status_code, 200, response.content)
        self.assert_cache_no_store(response)
        body = response.json()
        self.assert_detail_shape(body)
        self.assertEqual(body['name'], 'One one renamed')
        self.assertEqual(body['launch_url'], 'https://tool.example/launch-2')
        configuration.refresh_from_db()
        self.assertEqual(configuration.lti_1p1_client_key, STORED_CLIENT_KEY)
        self.assertEqual(configuration.lti_1p1_client_secret, STORED_CLIENT_SECRET)

    def test_patch_refuses_identity_credentials_and_read_only_members(self):
        lti11 = self.create_configuration(name='One one')
        lti13 = self.create_configuration(name='One three', version='lti_1p3')
        stored = {
            field: getattr(lti13, field)
            for field in ('name', 'version', 'context_type', 'context_key', 'updated_at')
        }
        stored_lti13_identity = (lti13.lti_1p3_client_id, lti13.lti_1p3_deployment_id)
        self.login(self.staff)

        cases = (
            (self.detail_path(lti13), {'context': {'type': 'site'}}, 'context'),
            (self.detail_path(lti13), {'version': 'lti_1p1'}, 'version'),
            (self.detail_path(lti13), {'lti_1p1': {'launch_url': LTI11_LAUNCH_URL}}, 'lti_1p1'),
            (self.detail_path(lti13), {'lti_1p3': {'client_id': 'smuggled'}}, 'lti_1p3.client_id'),
            (self.detail_path(lti13), {'lti_1p3': {'deployment_id': 'smuggled'}}, 'lti_1p3.deployment_id'),
            (self.detail_path(lti13), {'is_active': False}, 'is_active'),
            (self.detail_path(lti13), {'config_id': str(uuid.uuid4())}, 'config_id'),
            (self.detail_path(lti13), {'passport_id': str(uuid.uuid4())}, 'passport_id'),
            (self.detail_path(lti13), {'scope': {'course_keys': [COURSE_KEY]}}, 'scope'),
            (self.detail_path(lti13), {'privacy': {'pii_share_email': True}}, 'privacy.pii_share_email'),
            (self.detail_path(lti13), {'defaults': {'unknown_setting': 1}}, 'defaults.unknown_setting'),
            (self.detail_path(lti11), {'lti_1p1': {'client_key': 'smuggled'}}, 'lti_1p1.client_key'),
            (self.detail_path(lti11), {'lti_1p1': {'client_secret': 'smuggled'}}, 'lti_1p1.client_secret'),
        )
        for path, payload, field in cases:
            response = self.client.patch(path, payload, format='json')
            self.assert_field_error(response, field)
            self.assert_cache_no_store(response)

        lti13.refresh_from_db()
        lti11.refresh_from_db()
        for field, value in stored.items():
            self.assertEqual(getattr(lti13, field), value, field)
        self.assertEqual((lti13.lti_1p3_client_id, lti13.lti_1p3_deployment_id), stored_lti13_identity)
        self.assertEqual(lti11.lti_1p1_client_key, STORED_CLIENT_KEY)
        self.assertEqual(lti11.lti_1p1_client_secret, STORED_CLIENT_SECRET)

    def test_patch_validates_supplied_sections_against_stored_state(self):
        configuration = self.create_configuration(name='Merged', version='lti_1p3')
        self.login(self.staff)

        empty_section = self.client.patch(
            self.detail_path(configuration), {'lti_1p3': {}}, format='json',
        )
        self.assertEqual(empty_section.status_code, 200, empty_section.content)
        self.assertEqual(empty_section.json()['tool_key_mode'], 'keyset_url')
        self.assertTrue(empty_section.json()['tool_key_configured'])

        cases = (
            ({'lti_1p3': {'tool_key_mode': 'public_key'}}, 'lti_1p3.tool_public_key'),
            ({'defaults': {'custom_parameters': ['missing-equals']}}, 'defaults.custom_parameters'),
            ({'services': {'ags_mode': 'nonsense'}}, 'services.ags_mode'),
            ({'defaults': {'modal_width': 500}}, 'defaults.modal_width'),
        )
        for payload, field in cases:
            response = self.client.patch(self.detail_path(configuration), payload, format='json')
            self.assert_field_error(response, field)
            self.assert_cache_no_store(response)

        configuration.refresh_from_db()
        self.assertEqual(configuration.lti_1p3_tool_key_mode, 'keyset_url')
        self.assertEqual(configuration.modal_width, 80)
        self.assertEqual(configuration.open_tool_in, 'iframe')

    def test_patch_failure_keeps_stored_row(self):
        configuration = self.create_configuration(name='Stable', version='lti_1p3')
        updated_at = configuration.updated_at
        self.login(self.staff)

        response = self.client.patch(
            self.detail_path(configuration),
            {'name': 'Renamed', 'defaults': {'grade_weight': -1}},
            format='json',
        )

        self.assert_field_error(response, 'defaults.grade_weight')
        self.assert_cache_no_store(response)
        configuration.refresh_from_db()
        self.assertEqual(configuration.name, 'Stable')
        self.assertEqual(configuration.updated_at, updated_at)

    def test_converted_row_context_and_version_are_assigned_once(self):
        converted = converted_row(lti_1p3_tool_public_key=TOOL_PUBLIC_KEY)
        self.login(self.staff)

        detail = self.client.get(self.detail_path(converted))
        self.assertEqual(detail.status_code, 200, detail.content)
        body = detail.json()
        self.assert_detail_shape(body)
        self.assertIsNone(body['version'])
        self.assertIsNone(body['context'])
        self.assertIsNone(body['launch_url'])
        self.assertEqual(body['client_id'], COPIED_CLIENT_ID)
        self.assertEqual(body['deployment_id'], COPIED_DEPLOYMENT_ID)
        self.assertEqual(body['oidc_url'], LTI13_OIDC_URL)
        self.assertEqual(body['redirect_uris'], ['https://tool.example/redirect'])
        self.assertTrue(body['tool_key_configured'])
        self.assertNotIn(COPIED_RAW_CONTEXT_KEY, detail.content.decode())
        self.assert_secrets_absent(detail, TOOL_PUBLIC_KEY)

        listed = self.client.get(LIST_PATH)
        self.assertEqual(listed.json()['count'], 1)
        self.assertIsNone(listed.json()['results'][0]['context'])
        self.assertNotIn(COPIED_RAW_CONTEXT_KEY, listed.content.decode())

        assigned = self.client.patch(
            self.detail_path(converted), {'context': {'type': 'course', 'key': COURSE_KEY}}, format='json',
        )
        self.assertEqual(assigned.status_code, 200, assigned.content)
        self.assertEqual(assigned.json()['context'], {'type': 'course', 'key': COURSE_KEY})
        self.assertIsNone(assigned.json()['version'])
        converted.refresh_from_db()
        self.assertEqual(converted.context_type, 'course')
        self.assertEqual(converted.context_key, COURSE_KEY)

        combined = self.client.patch(
            self.detail_path(converted),
            {'context': {'type': 'site'}, 'version': 'lti_1p1'},
            format='json',
        )
        self.assert_field_error(combined, 'context')
        self.assert_cache_no_store(combined)
        converted.refresh_from_db()
        self.assertIsNone(converted.version)
        self.assertEqual(converted.context_type, 'course')

        versioned = self.client.patch(self.detail_path(converted), {'version': 'lti_1p3'}, format='json')
        self.assertEqual(versioned.status_code, 200, versioned.content)
        self.assertEqual(versioned.json()['version'], 'lti_1p3')

        replaced = self.client.patch(self.detail_path(converted), {'version': 'lti_1p1'}, format='json')
        self.assert_field_error(replaced, 'version')

        reassigned = self.client.patch(
            self.detail_path(converted), {'context': {'type': 'site'}}, format='json',
        )
        self.assert_field_error(reassigned, 'context')

    def test_unassigned_rows_render_no_context_and_are_hidden_from_non_staff(self):
        blank_keys = converted_row(
            name='No key', lti_1p3_tool_keyset_url='', lti_1p3_tool_public_key='',
        )
        legacy_keyset = converted_row(
            name='Legacy keyset', lti_1p3_tool_keyset_url='http://not-a-valid-url',
        )
        known_version = converted_row(
            name='Unassigned 1.3', version='lti_1p3', lti_1p3_tool_keyset_url='',
        )
        rows = (blank_keys, legacy_keyset, known_version)

        self.login(self.staff)
        for row, expected_configured in ((blank_keys, False), (legacy_keyset, True), (known_version, False)):
            response = self.client.get(self.detail_path(row))
            self.assertEqual(response.status_code, 200, response.content)
            body = response.json()
            self.assertIsNone(body['context'])
            self.assertEqual(body['tool_key_configured'], expected_configured)
            self.assert_secrets_absent(response, 'http://not-a-valid-url')

        listed = self.client.get(LIST_PATH)
        self.assertEqual(listed.status_code, 200, listed.content)
        self.assertEqual(
            {row['config_id']: row['context'] for row in listed.json()['results']},
            {str(row.passport_id): None for row in rows},
        )

        self.login(self.viewer)
        self.assertEqual(self.client.get(self.detail_path(blank_keys)).status_code, 404)
        self.assertEqual(self.client.get(LIST_PATH).json()['count'], 0)
        refused = self.client.patch(
            self.detail_path(blank_keys), {'context': {'type': 'course', 'key': COURSE_KEY}}, format='json',
        )
        self.assertEqual(refused.status_code, 404, refused.content)
        blank_keys.refresh_from_db()
        self.assertIsNone(blank_keys.context_type)
        self.assertEqual(blank_keys.context_key, COPIED_RAW_CONTEXT_KEY)


class AuthorityAndErrorTests(ReusableApiTestCase):
    """Authority and error journeys: ordering, disclosure and status mapping."""

    def test_hidden_and_missing_targets_are_indistinguishable(self):
        hidden = self.create_configuration(
            name='Hidden tool', context={'type': 'course', 'key': OTHER_COURSE_KEY},
        )
        missing = uuid.uuid4()
        self.login(self.viewer)

        for path in (self.detail_path(hidden), f'{LIST_PATH}{missing}/'):
            missing_detail = self.client.get(path)
            self.assertEqual(missing_detail.status_code, 404, missing_detail.content)
            self.assertIn('detail', missing_detail.json())
            self.assert_cache_no_store(missing_detail)

            missing_patch = self.client.patch(path, {'name': 'Renamed'}, format='json')
            self.assertEqual(missing_patch.status_code, 404, missing_patch.content)
            self.assert_cache_no_store(missing_patch)

            # A malformed body is refused before any lookup, so the target stays hidden.
            malformed = self.client.patch(path, {'unknown_member': 1}, format='json')
            self.assert_field_error(malformed, 'unknown_member')
            self.assert_cache_no_store(malformed)

            # A semantic error is refused after the lookup, which is still a 404.
            semantic = self.client.patch(path, {'name': ''}, format='json')
            self.assertEqual(semantic.status_code, 404, semantic.content)
            self.assert_cache_no_store(semantic)
            for response in (missing_detail, missing_patch, malformed, semantic):
                self.assertNotIn('Hidden tool', response.content.decode())
                self.assert_secrets_absent(response, STORED_CLIENT_KEY, STORED_CLIENT_SECRET)

    def test_visible_nonmanager_reads_but_cannot_manage(self):
        configuration = self.create_configuration(name='Visible tool')
        self.login(self.viewer)

        detail = self.client.get(self.detail_path(configuration))
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertFalse(detail.json()['can_manage'])

        refused = self.client.patch(self.detail_path(configuration), {'name': 'Renamed'}, format='json')
        self.assertEqual(refused.status_code, 403, refused.content)
        self.assertEqual(set(refused.json()), {'detail'})
        self.assert_cache_no_store(refused)

        refused_semantic = self.client.patch(self.detail_path(configuration), {'name': ''}, format='json')
        self.assertEqual(refused_semantic.status_code, 403, refused_semantic.content)
        self.assert_cache_no_store(refused_semantic)

        self.course_managers.add(self.viewer.username)
        allowed = self.client.patch(self.detail_path(configuration), {'name': 'Renamed'}, format='json')
        self.assertEqual(allowed.status_code, 200, allowed.content)
        self.assertTrue(allowed.json()['can_manage'])

        invalid = self.client.patch(self.detail_path(configuration), {'name': ''}, format='json')
        self.assert_field_error(invalid, 'name')
        self.assert_cache_no_store(invalid)

    def test_unauthenticated_and_inactive_accounts_reach_no_view(self):
        configuration = self.create_configuration(name='Private tool')
        self.client.logout()

        unauthenticated = (
            self.client.get(LIST_PATH),
            self.client.post(LIST_PATH, lti11_payload(), format='json'),
            self.client.get(self.detail_path(configuration)),
            self.client.patch(self.detail_path(configuration), {'name': 'Renamed'}, format='json'),
        )
        for response in unauthenticated:
            # Studio puts a JWT class first and challenges with 401; these session-only
            # test settings answer 403 because session authentication cannot challenge.
            self.assertIn(response.status_code, (401, 403), response.content)
            self.assert_cache_no_store(response)
        self.assertEqual(ReusableLtiConfiguration.objects.count(), 1)

        for helper in self.platform.values():
            helper.reset_mock()
        self.login(self.inactive)
        inactive_list = self.client.get(LIST_PATH)
        self.assertEqual(inactive_list.status_code, 403, inactive_list.content)
        self.assert_cache_no_store(inactive_list)
        for helper in ('user_is_global_staff', 'user_can_manage_course_configurations',
                       'get_studio_accessible_course_keys', 'get_course_display_names',
                       'get_course_keys_for_org', 'get_organization_display_names',
                       'get_active_organizations'):
            self.assert_not_called(helper)
        self.assertEqual(ReusableLtiConfiguration.objects.count(), 1)

    def assert_not_called(self, helper):
        """Assert one patched platform adapter was never consulted."""
        self.platform[helper].assert_not_called()

    def test_session_csrf_is_enforced(self):
        csrf_client = APIClient(enforce_csrf_checks=True)
        csrf_client.force_login(self.staff)

        refused = csrf_client.post(LIST_PATH, lti11_payload(name='CSRF tool'), format='json')
        self.assertEqual(refused.status_code, 403, refused.content)
        self.assert_cache_no_store(refused)
        self.assertFalse(ReusableLtiConfiguration.objects.filter(name='CSRF tool').exists())

        csrf_client.cookies[settings.CSRF_COOKIE_NAME] = CSRF_COOKIE_SECRET
        accepted = csrf_client.post(
            LIST_PATH, lti11_payload(name='CSRF tool'), format='json',
            HTTP_X_CSRFTOKEN=CSRF_COOKIE_SECRET,
        )
        self.assertEqual(accepted.status_code, 201, accepted.content)
        self.assert_cache_no_store(accepted)

    def test_options_metadata_renders_for_the_collection_and_the_instance(self):
        configuration = self.create_configuration(name='Options tool')
        self.login(self.viewer)

        collection = self.client.options(LIST_PATH)
        self.assertEqual(collection.status_code, 200, collection.content)
        self.assertEqual(set(collection.json()['actions']), {'POST'})

        detail = self.client.options(self.detail_path(configuration))
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertNotIn('actions', detail.json())

    def test_unsupported_write_methods_are_rejected_with_no_store(self):
        configuration = self.create_configuration(name='Methods tool')
        detail_path = self.detail_path(configuration)
        self.login(self.staff)

        for path in (LIST_PATH, detail_path):
            put = self.client.put(path, {'name': 'Renamed'}, format='json')
            self.assertEqual(put.status_code, 405, put.content)
            self.assert_cache_no_store(put)

            delete = self.client.delete(path)
            self.assertEqual(delete.status_code, 405, delete.content)
            self.assert_cache_no_store(delete)


@override_settings(ROOT_URLCONF=CMS_URLCONF)
class CreateRollbackTests(PlatformBoundaryMixin, TransactionTestCase):
    """A failed LTI 1.3 create rolls the inserted row back in a real transaction."""

    def test_lti_1p3_create_conflict_returns_400_without_field_and_rolls_back(self):
        self.login(self.staff)

        with patch.object(
            ReusableLtiConfiguration, 'generate_lti_1p3_keys_if_missing',
            side_effect=IntegrityError('duplicate key value'),
        ):
            response = self.client.post(LIST_PATH, lti13_payload(name='Conflict tool'), format='json')

        self.assertEqual(response.status_code, 400, response.content)
        self.assert_cache_no_store(response)
        body = response.json()
        self.assertIsInstance(body, list)
        self.assertTrue(body)
        self.assertFalse(ReusableLtiConfiguration.objects.filter(name='Conflict tool').exists())
        self.assertEqual(ReusableLtiConfiguration.objects.count(), 0)

    def test_failed_lti_1p3_create_leaves_no_row(self):
        self.login(self.staff)
        self.client.raise_request_exception = False

        with patch.object(
            ReusableLtiConfiguration, 'generate_lti_1p3_keys_if_missing',
            side_effect=RuntimeError('platform key generation failed'),
        ):
            response = self.client.post(LIST_PATH, lti13_payload(name='Rollback tool'), format='json')

        self.assertGreaterEqual(response.status_code, 500, response.content)
        self.assertFalse(ReusableLtiConfiguration.objects.filter(name='Rollback tool').exists())
        self.assertEqual(ReusableLtiConfiguration.objects.count(), 0)


@override_settings(ROOT_URLCONF=CMS_URLCONF)
class CmsMountTests(SimpleTestCase):
    """The CMS mount exposes the management routes under the plugin namespace only."""

    def test_management_routes_use_the_router_names_in_the_plugin_namespace(self):
        passport_id = uuid.uuid4()
        for path, url_name in (
            (LIST_PATH, 'reusable_configuration-list'),
            (f'{LIST_PATH}{passport_id}/', 'reusable_configuration-detail'),
        ):
            match = resolve(path)
            self.assertEqual(match.namespace, 'lti_consumer')
            self.assertEqual(match.url_name, url_name)

        self.assertEqual(reverse('lti_consumer:reusable_configuration-list'), LIST_PATH)
        self.assertEqual(
            reverse('lti_consumer:reusable_configuration-detail', kwargs={'passport_id': passport_id}),
            f'{LIST_PATH}{passport_id}/',
        )

    def test_management_routes_require_the_trailing_slash(self):
        # ADR 0038: no slashless route exists, so an unsafe method fails rather than redirects.
        for path in (LIST_PATH.rstrip('/'), f'{LIST_PATH}{uuid.uuid4()}'):
            with self.assertRaises(Resolver404):
                resolve(path)

    def test_detail_lookup_stays_uuid_shaped(self):
        # The router's free-form lookup is narrowed back to the uuid converter it replaced.
        for identifier in ('not-a-passport', str(uuid.uuid4()).upper()):
            with self.assertRaises(Resolver404):
                resolve(f'{LIST_PATH}{identifier}/')

    def test_lms_routes_are_absent_from_the_cms_mount(self):
        for path in (
            '/api/lti_consumer/v1/launch/',
            f'/api/lti_consumer/v1/public_keysets/{uuid.uuid4()}',
            f'/api/lti_consumer/v1/token/{uuid.uuid4()}',
        ):
            with self.assertRaises(Resolver404):
                resolve(path)

    def test_app_registration_declares_both_mounts(self):
        url_config = LTIConsumerApp.plugin_app['url_config']
        self.assertEqual(url_config['cms.djangoapp'], {
            'namespace': 'lti_consumer',
            'regex': '^api/',
            'relative_path': 'plugin.reusable_urls',
        })
        self.assertEqual(url_config['lms.djangoapp'], {
            'namespace': 'lti_consumer',
            'regex': '^api/',
            'relative_path': 'plugin.urls',
        })


@override_settings(ROOT_URLCONF=LMS_URLCONF)
class LmsMountTests(SimpleTestCase):
    """The LMS mount keeps its endpoints and names after the CMS registration."""

    def test_lms_routes_keep_their_names_and_prefix(self):
        passport_id = uuid.uuid4()
        self.assertEqual(
            reverse('lti_consumer:lti_consumer.public_keyset_endpoint', kwargs={'passport_id': passport_id}),
            f'/api/lti_consumer/v1/public_keysets/{passport_id}',
        )
        self.assertEqual(
            reverse('lti_consumer:lti_consumer.access_token', kwargs={'passport_id': passport_id}),
            f'/api/lti_consumer/v1/token/{passport_id}',
        )
        self.assertEqual(
            reverse('lti_consumer:lti_consumer.launch_gate'),
            '/api/lti_consumer/v1/launch/',
        )

    def test_management_routes_are_absent_from_the_lms_mount(self):
        with self.assertRaises(Resolver404):
            resolve(LIST_PATH)
