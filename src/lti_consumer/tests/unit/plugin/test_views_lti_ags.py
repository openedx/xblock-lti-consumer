"""
Tests for LTI Advantage Assignments and Grades Service views.
"""
import json
from datetime import timedelta
from unittest.mock import Mock, patch

import ddt
from Cryptodome.PublicKey import RSA
from django.urls import reverse
from django.utils import timezone
from opaque_keys.edx.keys import UsageKey
from rest_framework.test import APITransactionTestCase

from lti_consumer.lti_xblock import LtiConsumerXBlock
from lti_consumer.lti_1p3.extensions.rest_framework.permissions import LtiAgsPermissions
from lti_consumer.plugin.views import (
    _ags_field_value,
    _ags_payload_keys,
    _custom_parameter_names,
    _summarize_ags_error,
    _truncate_for_log,
)
from lti_consumer.models import LtiAgsLineItem, LtiAgsScore, LtiConfiguration
from lti_consumer.tests.test_utils import EnableLoggingMixin, TestBaseWithPatch, make_xblock


class LtiAgsLineItemViewSetTestCase(APITransactionTestCase, TestBaseWithPatch):
    """
    Test `LtiAgsLineItemViewset` Class.
    """
    def setUp(self):
        super().setUp()

        # Create custom LTI Block
        rsa_key = RSA.generate(2048)
        self.public_key = rsa_key.publickey().export_key()

        self.xblock_attributes = {
            'lti_version': 'lti_1p3',
            'lti_1p3_launch_url': 'http://tool.example/launch',
            'lti_1p3_oidc_url': 'http://tool.example/oidc',
            # Intentionally using the same key for tool key to
            # allow using signing methods and make testing easier.
            'lti_1p3_tool_public_key': self.public_key,
            'lti_advantage_ags_mode': 'programmatic',
            # xblock due date related attributes
            'due': timezone.now(),
            'graceperiod': timedelta(days=2),
            'accept_grades_past_due': False,
        }
        self.xblock = make_xblock('lti_consumer', LtiConsumerXBlock, self.xblock_attributes)

        # Create configuration
        self.lti_config = LtiConfiguration.objects.create(
            location=self.xblock.scope_ids.usage_id,
            version=LtiConfiguration.LTI_1P3,
        )

        # Patch internal method to avoid calls to modulestore
        patcher = patch(
            'lti_consumer.plugin.compat.load_enough_xblock',
        )
        self.addCleanup(patcher.stop)
        self._load_block_patch = patcher.start()
        self._load_block_patch.return_value = self.xblock

        self._mock_user = Mock()
        compat_mock = patch("lti_consumer.signals.signals.compat")
        self.addCleanup(compat_mock.stop)
        self._compat_mock = compat_mock.start()
        self._compat_mock.get_user_from_external_user_id.return_value = self._mock_user
        self._compat_mock.load_block_as_user.return_value = self.xblock

    def _set_lti_token(self, scopes=None):
        """
        Generates and sets a LTI Auth token in the request client.
        """
        if not scopes:
            scopes = ''

        consumer = self.lti_config.get_lti_consumer()
        token = consumer.key_handler.encode_and_sign({
            "iss": "https://example.com",
            "scopes": scopes,
        })
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {token}"
        )


@ddt.ddt
class LtiAgsLogHelpersTest(TestBaseWithPatch):
    """
    Test the log-sanitizing helpers used by `LtiAgsLineItemViewset` request/response logging.
    """

    def test_truncate_for_log(self):
        """
        Test a tool-supplied value is escaped, capped, and escaped before it is capped.
        """
        # Unescaped, either of these forges what looks like a second log line.
        self.assertEqual(_truncate_for_log('real\nFAKE\rLINE'), 'real\\nFAKE\\rLINE')
        self.assertEqual(len(_truncate_for_log('x' * 500)), 200)
        # Escaping after truncating would expand 200 newlines back out to 400 characters.
        self.assertEqual(_truncate_for_log('\n' * 500), '\\n' * 100)

    @ddt.data(
        # An absent key and an explicit null must not look the same: an AGS "erase score"
        # request nulls `scoreGiven` rather than omitting it.
        ({}, 'scoreGiven', 'missing'),
        ({'scoreGiven': None}, 'scoreGiven', 'None'),
        # A score of 0 is a real score, not a falsy value to swallow.
        ({'scoreGiven': 0}, 'scoreGiven', '0'),
        ({'resourceId': 'x' * 500}, 'resourceId', 'x' * 200),
        # `userId` and `comment` carry a persistent identifier and arbitrary free text, so
        # only their length is logged -- on the same missing/None convention.
        ({'userId': 'abc123'}, 'userId', '<6 chars>'),
        ({'comment': 'nice work'}, 'comment', '<9 chars>'),
        ({}, 'comment', 'missing'),
        ({'userId': None}, 'userId', 'None'),
        # A JSON array body supports no key lookup at all; 'n/a' is reserved for that.
        (['not', 'a', 'mapping'], 'scoreGiven', 'n/a'),
    )
    @ddt.unpack
    def test_ags_field_value(self, payload, field, expected):
        """
        Test each payload shape maps to the value that gets logged.
        """
        self.assertEqual(_ags_field_value(payload, field), expected)

    def test_ags_payload_keys(self):
        """
        Test the key list is capped by count, and each key by length.
        """
        keys = _ags_payload_keys({f'key{i}': i for i in range(50)}, max_keys=20)
        self.assertEqual(len(keys), 21)
        self.assertEqual(keys[-1], '<+30 more>')

        self.assertEqual(_ags_payload_keys({'k' * 500: 1}, max_len=50), ['k' * 50])
        self.assertEqual(_ags_payload_keys(['not', 'a', 'mapping']), [])

    def test_summarize_ags_error(self):
        """
        Test a DRF error body is reduced to one message per field, and other shapes pass through.
        """
        self.assertEqual(
            _summarize_ags_error({'scoreMaximum': ['is required', 'and must be positive']}),
            {'scoreMaximum': 'is required'},
        )
        self.assertEqual(_summarize_ags_error({'detail': 'not a list'}), {'detail': 'not a list'})
        self.assertEqual(len(_summarize_ags_error({'detail': ['x' * 500]})['detail']), 200)
        self.assertEqual(_summarize_ags_error('plain string error'), 'plain string error')

    def test_custom_parameter_names(self):
        """
        Test the parameter names are logged without their values.
        """
        self.assertEqual(
            _custom_parameter_names({'due': '2026-01-01', 'api_key': 's3cr3t'}),
            ['due', 'api_key'],
        )
        # Nothing with names to take, so nothing to log -- and nothing to raise from a log call.
        self.assertEqual(_custom_parameter_names(None), [])


@ddt.ddt
class LtiAgsViewSetTokenTests(EnableLoggingMixin, LtiAgsLineItemViewSetTestCase):
    """
    Test `LtiAgsLineItemViewset` token based requests/responses.
    """

    def setUp(self):
        super().setUp()

        # LineItem endpoint
        self.lineitem_endpoint = reverse(
            'lti_consumer:lti-ags-view-list',
            kwargs={
                "lti_config_id": self.lti_config.id
            }
        )

    def test_lti_ags_view_no_token(self):
        """
        Test the LTI AGS list view when there's no token.
        """
        response = self.client.get(self.lineitem_endpoint)
        self.assertEqual(response.status_code, 403)

    @ddt.data("Bearer invalid-token", "test", "Token with more items")
    def test_lti_ags_view_invalid_token(self, authorization):
        """
        Test the LTI AGS list view when there's an invalid token.
        """
        self.client.credentials(HTTP_AUTHORIZATION=authorization)
        response = self.client.get(self.lineitem_endpoint)

        self.assertEqual(response.status_code, 403)

    def test_lti_ags_token_missing_scopes(self):
        """
        Test the LTI AGS list view when there's a valid token without valid scopes.
        """
        self._set_lti_token()
        response = self.client.get(self.lineitem_endpoint)
        self.assertEqual(response.status_code, 403)

    def test_denied_request_is_logged_with_a_reason(self):
        """
        Test a 403 is explainable from the logs alone: the request, the reason, the outcome.
        """
        self._set_lti_token()

        with self.assertLogs('lti_consumer', level='INFO') as logs:
            response = self.client.get(self.lineitem_endpoint)

        self.assertEqual(response.status_code, 403)
        output = '\n'.join(logs.output)

        self.assertIn('INFO:lti_consumer.plugin.views:LTI AGS request received', output)
        # The scope check says why, naming what was accepted against what the token granted.
        self.assertIn('LTI 1.3 token scope check', output)
        self.assertIn('accepted_scopes_any_of=[\'https://purl.imsglobal.org/spec/lti-ags/scope/lineitem', output)
        self.assertIn('granted=False', output)
        # The outcome is an error, so the response line is a WARNING rather than an INFO.
        self.assertIn('WARNING:lti_consumer.plugin.views:LTI AGS response returned', output)
        self.assertIn('status_code=403', output)

    def test_log_lines_cannot_be_forged_from_the_url(self):
        """
        Test a newline in the URL cannot forge a log line, on any line the request writes.

        `initial()` logs before authentication and before throttling, and DRF's default
        `[^/.]+` lookup matches a decoded newline, so an unauthenticated caller could
        otherwise write a log line of their choosing by requesting `/lti-ags/1%0AFORGED`.
        """
        base = reverse(
            'lti_consumer:lti-ags-view-list',
            kwargs={"lti_config_id": self.lti_config.id},
        )

        with self.assertLogs('lti_consumer', level='INFO') as logs:
            response = self.client.get(f'{base}/1%0AFORGED')

        # Routed to the view and logged before authentication rejected it.
        self.assertIn(response.status_code, (401, 403))
        # Both the request line and the response line carry the id, escaped.
        self.assertEqual(sum('FORGED' in line for line in logs.output), 2)
        for line in logs.output:
            self.assertNotIn('\n', line)

    def test_denial_before_the_scope_check_is_logged(self):
        """
        Test a denial that never reaches the token scope check still leaves a trace.

        `get_permission_scopes` returns [] for an action it does not know, and
        `has_permission` then refuses without calling `check_token` -- so the scope comparison
        that explains every other 403 never runs.
        """
        request = Mock()
        request.headers = {'Authorization': 'Bearer token'}
        view = Mock()
        view.action = 'an-action-with-no-scopes'

        permission = LtiAgsPermissions()
        self.assertEqual(permission.get_permission_scopes(request, view), [])

        with self.assertLogs('lti_consumer', level='WARNING') as logs:
            allowed = permission.has_permission(request, view)

        self.assertFalse(allowed)
        request.lti_consumer.check_token.assert_not_called()
        self.assertIn('no scopes are defined', logs.output[0])
        self.assertIn('an-action-with-no-scopes', logs.output[0])

    def test_unparseable_body_is_rejected_by_authentication_first(self):
        """
        Test the body is not parsed before `super().initial()` has authenticated the request.

        Reading `request.data` is what makes DRF parse the body. Doing that first turned an
        unparseable body into a 400 (and a wrong Content-Type into a 415) before authentication
        could reject it, and the parse error was raised from inside the logging call's own
        arguments -- so the one request most worth a log line produced none at all.
        """
        with self.assertLogs('lti_consumer', level='DEBUG') as logs:
            response = self.client.post(
                self.lineitem_endpoint,
                data='{not valid json',
                content_type='application/vnd.ims.lis.v2.lineitem+json',
            )

        # Rejected by authentication/permissions, not by the body parser: a 400 or a 415 here
        # would mean the body had been parsed before the credentials were checked.
        self.assertEqual(response.status_code, 403)
        output = '\n'.join(logs.output)
        self.assertIn('LTI AGS request received', output)
        # Even with DEBUG on, the payload line is never reached, so the body is never parsed.
        self.assertNotIn('LTI AGS request payload', output)

    def test_accepted_request_is_logged_with_its_outcome(self):
        """
        Test an accepted request logs the same request/response pair, with no error summary.
        """
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/lineitem.readonly')

        with self.assertLogs('lti_consumer.plugin.views', level='INFO') as logs:
            response = self.client.get(self.lineitem_endpoint)

        self.assertEqual(response.status_code, 200)
        output = '\n'.join(logs.output)
        self.assertIn('INFO:lti_consumer.plugin.views:LTI AGS request received', output)
        self.assertIn('INFO:lti_consumer.plugin.views:LTI AGS response returned', output)
        self.assertIn('status_code=200 error=None', output)

    def test_request_payload_is_logged_at_debug(self):
        """
        Test the payload fields are DEBUG, and are only read once DEBUG is on.
        """
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/lineitem.readonly')

        with self.assertLogs('lti_consumer.plugin.views', level='DEBUG') as logs:
            response = self.client.get(f'{self.lineitem_endpoint}?resource_id=rid')

        self.assertEqual(response.status_code, 200)
        payload_line = next(line for line in logs.output if 'LTI AGS request payload' in line)
        self.assertTrue(payload_line.startswith('DEBUG:'), payload_line)
        self.assertIn("payload_keys=['resource_id']", payload_line)
        self.assertIn('scoreGiven=missing', payload_line)


@ddt.ddt
class LtiAgsViewSetLineItemTests(LtiAgsLineItemViewSetTestCase):
    """
    Test `LtiAgsLineItemViewset` LineItem based requests/responses.
    """

    def setUp(self):
        super().setUp()

        # LineItem endpoint
        self.lineitem_endpoint = reverse(
            'lti_consumer:lti-ags-view-list',
            kwargs={
                "lti_config_id": self.lti_config.id
            }
        )

    @ddt.data(
        'https://purl.imsglobal.org/spec/lti-ags/scope/lineitem.readonly',
        'https://purl.imsglobal.org/spec/lti-ags/scope/lineitem'
    )
    def test_lti_ags_list_permissions(self, scopes):
        """
        Test the LTI AGS list view when there's token valid scopes.
        """
        self._set_lti_token(scopes)
        # Test with no LineItems
        response = self.client.get(self.lineitem_endpoint)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

    def test_lti_ags_list(self):
        """
        Test the LTI AGS list.
        """
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/lineitem.readonly')

        # Create LineItem
        line_item = LtiAgsLineItem.objects.create(
            lti_configuration=self.lti_config,
            resource_id="test",
            resource_link_id=self.xblock.scope_ids.usage_id,
            label="test label",
            score_maximum=100
        )

        # Retrieve & check
        response = self.client.get(self.lineitem_endpoint)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['content-type'], 'application/vnd.ims.lis.v2.lineitemcontainer+json')
        self.assertEqual(
            response.data,
            [
                {
                    'id': f'http://testserver/lti_consumer/v1/lti/{self.lti_config.id}/lti-ags/{line_item.id}',
                    'resourceId': 'test',
                    'scoreMaximum': 100,
                    'label': 'test label',
                    'tag': '',
                    'resourceLinkId': str(self.xblock.scope_ids.usage_id),
                    'startDateTime': None,
                    'endDateTime': None,
                }
            ]
        )

    def test_lti_ags_retrieve(self):
        """
        Test the LTI AGS retrieve endpoint.
        """
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/lineitem.readonly')

        # Create LineItem
        line_item = LtiAgsLineItem.objects.create(
            lti_configuration=self.lti_config,
            resource_id="test",
            resource_link_id=self.xblock.scope_ids.usage_id,
            label="test label",
            score_maximum=100
        )

        # Retrieve & check
        lineitem_detail_url = reverse(
            'lti_consumer:lti-ags-view-detail',
            kwargs={
                "lti_config_id": self.lti_config.id,
                "pk": line_item.id
            }
        )
        response = self.client.get(lineitem_detail_url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            {
                'id': f'http://testserver/lti_consumer/v1/lti/{self.lti_config.id}/lti-ags/{line_item.id}',
                'resourceId': 'test',
                'scoreMaximum': 100,
                'label': 'test label',
                'tag': '',
                'resourceLinkId': str(self.xblock.scope_ids.usage_id),
                'startDateTime': None,
                'endDateTime': None,
            }
        )

    def test_create_lti_lineitem_validation(self):
        """
        Test LTI LineItem Creation Validation.
        """
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/lineitem')

        response = self.client.post(
            self.lineitem_endpoint,
            data=json.dumps({
                'scoreMaximum': 100,
                'label': 'test',
                'tag': 'score',
            }),
            content_type="application/vnd.ims.lis.v2.lineitem+json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            str(response.data['non_field_errors'][0]),
            'Must provide at least one of resource_id or resource_link_id'
        )

    def test_create_lineitem(self):
        """
        Test the LTI AGS LineItem Creation.
        """
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/lineitem')

        # Create LineItem
        response = self.client.post(
            self.lineitem_endpoint,
            data=json.dumps({
                'resourceId': 'test',
                'scoreMaximum': 100,
                'label': 'test',
                'tag': 'score',
                'resourceLinkId': str(self.xblock.scope_ids.usage_id),
            }),
            content_type="application/vnd.ims.lis.v2.lineitem+json",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            response.data,
            {
                'id': 'http://testserver/lti_consumer/v1/lti/1/lti-ags/1',
                'resourceId': 'test',
                'scoreMaximum': 100,
                'label': 'test',
                'tag': 'score',
                'resourceLinkId': str(self.xblock.scope_ids.usage_id),
                'startDateTime': None,
                'endDateTime': None,
            }
        )
        self.assertEqual(LtiAgsLineItem.objects.all().count(), 1)
        line_item = LtiAgsLineItem.objects.get()
        self.assertEqual(line_item.resource_id, 'test')
        self.assertEqual(line_item.score_maximum, 100)
        self.assertEqual(line_item.label, 'test')
        self.assertEqual(line_item.tag, 'score')
        self.assertEqual(str(line_item.resource_link_id), str(self.xblock.scope_ids.usage_id))

    def test_create_lineitem_ags_disabled(self):
        """
        Test that LineItem creation returns 403 when AGS is disabled on the
        block, even with a correctly scoped token.
        """
        self.xblock.lti_advantage_ags_mode = 'disabled'
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/lineitem')

        response = self.client.post(
            self.lineitem_endpoint,
            data=json.dumps({
                'resourceId': 'test',
                'scoreMaximum': 100,
                'label': 'test',
                'tag': 'score',
                'resourceLinkId': str(self.xblock.scope_ids.usage_id),
            }),
            content_type="application/vnd.ims.lis.v2.lineitem+json",
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(LtiAgsLineItem.objects.all().count(), 0)

    def test_create_lineitem_ags_declarative(self):
        """
        Test that LineItem creation returns 403 in declarative mode.

        Declarative mode means the platform supplies the line item and the tool submits grades
        against it -- the field's help text is "Allow tools to submit grades only". The tool
        still needs the `lineitem` scope there to read it and to post scores, so the scope on
        its own cannot distinguish the two modes.
        """
        self.xblock.lti_advantage_ags_mode = 'declarative'
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/lineitem')

        response = self.client.post(
            self.lineitem_endpoint,
            data=json.dumps({
                'resourceId': 'test',
                'scoreMaximum': 100,
                'label': 'test',
                'tag': 'score',
                'resourceLinkId': str(self.xblock.scope_ids.usage_id),
            }),
            content_type="application/vnd.ims.lis.v2.lineitem+json",
        )

        self.assertEqual(response.status_code, 403)
        # Declarative mode creates the platform's own line item from the block, so the count is
        # not zero here -- what matters is that the tool's line item was not created.
        self.assertFalse(LtiAgsLineItem.objects.filter(resource_id='test', label='test').exists())

    def test_modify_lineitem_ags_declarative(self):
        """
        Test that modifying or deleting the platform's line item is refused in declarative mode.

        The line item in declarative mode is the one the platform created from the block, and
        deleting it takes its scores with it.
        """
        self.xblock.lti_advantage_ags_mode = 'declarative'
        line_item, lineitem_detail_url = self._create_line_item()
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/lineitem')

        update = self.client.put(
            lineitem_detail_url,
            data=json.dumps({
                'resourceId': 'test',
                'scoreMaximum': 50,
                'label': 'changed',
                'tag': 'score',
                'resourceLinkId': str(self.xblock.scope_ids.usage_id),
            }),
            content_type="application/vnd.ims.lis.v2.lineitem+json",
        )
        self.assertEqual(update.status_code, 403)

        delete = self.client.delete(lineitem_detail_url)
        self.assertEqual(delete.status_code, 403)

        line_item.refresh_from_db()
        self.assertEqual(line_item.label, 'test label')

    def test_read_lineitem_ags_declarative(self):
        """
        Test that declarative mode still allows reading line items.

        Only the actions that create, modify or remove a line item are refused; a tool that
        cannot read the line item cannot find the one to post a score to.
        """
        self.xblock.lti_advantage_ags_mode = 'declarative'
        _, lineitem_detail_url = self._create_line_item()
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/lineitem.readonly')

        self.assertEqual(self.client.get(self.lineitem_endpoint).status_code, 200)
        self.assertEqual(self.client.get(lineitem_detail_url).status_code, 200)

    def test_create_lineitem_invalid_resource_link_id(self):
        """
        Test the LTI AGS Lineitem creation when passing invalid resource link id.
        """
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/lineitem')

        # Create LineItem
        response = self.client.post(
            self.lineitem_endpoint,
            data=json.dumps({
                'resourceId': 'test',
                'scoreMaximum': 100,
                'label': 'test',
                'tag': 'score',
                'resourceLinkId': 'invalid-resource-link',
            }),
            content_type="application/vnd.ims.lis.v2.lineitem+json",
        )

        self.assertEqual(response.status_code, 400)

    def _create_line_item(self):
        """
        Create a LineItem and return it with its detail URL.
        """
        line_item = LtiAgsLineItem.objects.create(
            lti_configuration=self.lti_config,
            resource_id="test",
            resource_link_id=self.xblock.scope_ids.usage_id,
            label="test label",
            score_maximum=100
        )
        lineitem_detail_url = reverse(
            'lti_consumer:lti-ags-view-detail',
            kwargs={
                "lti_config_id": self.lti_config.id,
                "pk": line_item.id
            }
        )
        return line_item, lineitem_detail_url

    def test_delete_lineitem(self):
        """
        Test that a token with the lineitem scope can delete a LineItem.
        """
        line_item, lineitem_detail_url = self._create_line_item()
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/lineitem')

        response = self.client.delete(lineitem_detail_url)

        self.assertEqual(response.status_code, 204)
        self.assertFalse(LtiAgsLineItem.objects.filter(id=line_item.id).exists())

        # The deleted LineItem is no longer listed
        response = self.client.get(self.lineitem_endpoint)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

    def test_delete_lineitem_readonly_scope(self):
        """
        Test that a token with only the readonly scope cannot delete a LineItem.
        """
        line_item, lineitem_detail_url = self._create_line_item()
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/lineitem.readonly')

        response = self.client.delete(lineitem_detail_url)

        self.assertEqual(response.status_code, 403)
        self.assertTrue(LtiAgsLineItem.objects.filter(id=line_item.id).exists())

    def test_delete_lineitem_other_configuration(self):
        """
        Test that a token cannot delete a LineItem of another LTI configuration.
        """
        other_config = LtiConfiguration.objects.create(
            location=UsageKey.from_string('block-v1:course+test+2020+type@lti_consumer+block@other'),
            version=LtiConfiguration.LTI_1P3,
        )
        line_item = LtiAgsLineItem.objects.create(
            lti_configuration=other_config,
            resource_id="test",
            resource_link_id=self.xblock.scope_ids.usage_id,
            label="test label",
            score_maximum=100
        )
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/lineitem')

        response = self.client.delete(
            reverse(
                'lti_consumer:lti-ags-view-detail',
                kwargs={
                    "lti_config_id": self.lti_config.id,
                    "pk": line_item.id
                }
            )
        )

        self.assertEqual(response.status_code, 404)
        self.assertTrue(LtiAgsLineItem.objects.filter(id=line_item.id).exists())


@ddt.ddt
class LtiAgsViewSetScoresTests(LtiAgsLineItemViewSetTestCase):
    """
    Test `LtiAgsLineItemViewset` Score Publishing requests/responses.
    """

    def setUp(self):
        super().setUp()

        # Create LineItem
        self.line_item = LtiAgsLineItem.objects.create(
            lti_configuration=self.lti_config,
            resource_id="test",
            resource_link_id=self.xblock.scope_ids.usage_id,
            label="test label",
            score_maximum=100
        )

        self.primary_user_id = "primary"
        self.secondary_user_id = "secondary"

        self.early_timestamp = "2020-01-01T18:54:36.736000+00:00"
        self.middle_timestamp = "2021-01-01T18:54:36.736000+00:00"
        self.late_timestamp = "2022-01-01T18:54:36.736000+00:00"

        # Scores endpoint
        self.scores_endpoint = reverse(
            'lti_consumer:lti-ags-view-scores',
            kwargs={
                "lti_config_id": self.lti_config.id,
                "pk": self.line_item.id
            }
        )

    def test_create_score_ags_declarative(self):
        """
        Test that grade submission still works in declarative mode.

        Declarative mode exists precisely so a tool can post grades against the line item the
        platform created. Refusing the line item write actions there must not touch scores --
        that would break the default configuration's whole purpose.
        """
        self.xblock.lti_advantage_ags_mode = 'declarative'
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/score')

        response = self.client.post(
            self.scores_endpoint,
            data=json.dumps({
                "timestamp": self.early_timestamp,
                "scoreGiven": 83,
                "scoreMaximum": 100,
                "comment": "This is exceptional work.",
                "activityProgress": LtiAgsScore.COMPLETED,
                "gradingProgress": LtiAgsScore.FULLY_GRADED,
                "userId": self.primary_user_id
            }),
            content_type="application/vnd.ims.lis.v1.score+json",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(LtiAgsScore.objects.all().count(), 1)

    def test_results_ags_declarative(self):
        """
        Test that reading results still works in declarative mode.
        """
        self.xblock.lti_advantage_ags_mode = 'declarative'
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/result.readonly')

        results_endpoint = reverse(
            'lti_consumer:lti-ags-view-results',
            kwargs={"lti_config_id": self.lti_config.id, "pk": self.line_item.id},
        )

        self.assertEqual(self.client.get(results_endpoint).status_code, 200)

    def test_create_score(self):
        """
        Test the LTI AGS LineItem Score Creation.
        """
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/score')

        # Create Score
        response = self.client.post(
            self.scores_endpoint,
            data=json.dumps({
                "timestamp": self.early_timestamp,
                "scoreGiven": 83,
                "scoreMaximum": 100,
                "comment": "This is exceptional work.",
                "activityProgress": LtiAgsScore.COMPLETED,
                "gradingProgress": LtiAgsScore.FULLY_GRADED,
                "userId": self.primary_user_id
            }),
            content_type="application/vnd.ims.lis.v1.score+json",
        )

        self.assertEqual(LtiAgsScore.objects.all().count(), 1)
        self.assertEqual(response.status_code, 201)

        # The serializer replaces `+00:00` with `Z`
        response_timestamp = self.early_timestamp.replace('+00:00', 'Z')
        self.assertEqual(
            response.data,
            {
                "timestamp": response_timestamp,
                "scoreGiven": 83.0,
                "scoreMaximum": 100.0,
                "comment": "This is exceptional work.",
                "activityProgress": LtiAgsScore.COMPLETED,
                "gradingProgress": LtiAgsScore.FULLY_GRADED,
                "userId": self.primary_user_id
            }
        )

        score = LtiAgsScore.objects.get(line_item=self.line_item, user_id=self.primary_user_id)
        self.assertEqual(score.line_item.id, self.line_item.id)
        self.assertEqual(score.timestamp.isoformat(), self.early_timestamp)
        self.assertEqual(score.score_given, 83.0)
        self.assertEqual(score.score_maximum, 100.0)
        self.assertEqual(score.activity_progress, LtiAgsScore.COMPLETED)
        self.assertEqual(score.grading_progress, LtiAgsScore.FULLY_GRADED)
        self.assertEqual(score.user_id, self.primary_user_id)

    def test_create_score_ags_disabled(self):
        """
        Test that Score creation returns 403 and publishes no grade when AGS
        is disabled on the block, even with a correctly scoped token.
        """
        self.xblock.lti_advantage_ags_mode = 'disabled'
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/score')

        with patch.object(self.xblock, 'set_user_module_score') as set_score_mock:
            response = self.client.post(
                self.scores_endpoint,
                data=json.dumps({
                    "timestamp": self.early_timestamp,
                    "scoreGiven": 83,
                    "scoreMaximum": 100,
                    "activityProgress": LtiAgsScore.COMPLETED,
                    "gradingProgress": LtiAgsScore.FULLY_GRADED,
                    "userId": self.primary_user_id
                }),
                content_type="application/vnd.ims.lis.v1.score+json",
            )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(LtiAgsScore.objects.all().count(), 0)
        set_score_mock.assert_not_called()

    @ddt.data(None, "")
    def test_create_score_without_comment(self, comment):
        """
        Test the LTI AGS LineItem Score Creation when comment is omitted or blank.
        """
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/score')

        data = {
            "timestamp": self.early_timestamp,
            "scoreGiven": 83,
            "scoreMaximum": 100,
            "activityProgress": LtiAgsScore.COMPLETED,
            "gradingProgress": LtiAgsScore.FULLY_GRADED,
            "userId": self.primary_user_id,
        }
        if comment is not None:
            data["comment"] = comment

        response = self.client.post(
            self.scores_endpoint,
            data=json.dumps(data),
            content_type="application/vnd.ims.lis.v1.score+json",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(LtiAgsScore.objects.filter(
            line_item=self.line_item,
            user_id=self.primary_user_id
        ).count(), 1)

        score = LtiAgsScore.objects.get(line_item=self.line_item, user_id=self.primary_user_id)
        if comment is None:
            self.assertIsNone(score.comment)
        else:
            self.assertEqual(score.comment, comment)
        score.delete()

    def _post_lti_score(self, override_data=None):
        """
        Helper method to post a LTI score
        """
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/score')

        data = {
            "timestamp": self.early_timestamp,
            "scoreGiven": 83,
            "scoreMaximum": 100,
            "comment": "This is exceptional work.",
            "activityProgress": LtiAgsScore.COMPLETED,
            "gradingProgress": LtiAgsScore.FULLY_GRADED,
            "userId": self.primary_user_id,
        }

        if override_data:
            data.update(override_data)

        self.client.post(
            self.scores_endpoint,
            data=json.dumps(data),
            content_type="application/vnd.ims.lis.v1.score+json",
        )

    @ddt.data(
        LtiAgsScore.PENDING,
        LtiAgsScore.PENDING_MANUAL,
        LtiAgsScore.FAILED,
        LtiAgsScore.NOT_READY,
    )
    def test_grade_publish_not_called_when_pending(self, grading_progress):
        """
        Check that the grade is not submmitted to LMS if the status is a pending one.
        """
        # Set xblock attribute and make score request
        self.xblock.has_score = True
        self._post_lti_score({
            "gradingProgress": grading_progress,
        })

        self._compat_mock.load_block_as_user.assert_not_called()
        self._compat_mock.get_user_from_external_user_id.assert_not_called()

    def test_xblock_grade_publish_on_score_save(self):
        """
        Test that the grade is submitted when gradingProgress is `FullyGraded`.
        """
        # Set up LMS mocks
        self._compat_mock.load_block_as_user.return_value = self.xblock
        self._compat_mock.get_user_from_external_user_id.return_value = 'user_mock'
        self.xblock.set_user_module_score = Mock()

        # Set xblock attribute and make score request
        self.xblock.has_score = True
        self._post_lti_score({
            "gradingProgress": "FullyGraded",
        })

        # Check if publish grade was called
        self.xblock.set_user_module_score.assert_called_once()
        self._compat_mock.get_user_from_external_user_id.assert_called_once()
        self._compat_mock.load_block_as_user.assert_called_once()

        call_args = self.xblock.set_user_module_score.call_args.args
        self.assertEqual(call_args, ('user_mock', 0.83, 1, 'This is exceptional work.'))

    def test_xblock_grade_publish_with_zero_score(self):
        """
        Test that a `scoreGiven` of 0 is published to the LMS end-to-end.
        """
        # Set up LMS mocks
        self._compat_mock.load_block_as_user.return_value = self.xblock
        self._compat_mock.get_user_from_external_user_id.return_value = 'user_mock'
        self.xblock.set_user_module_score = Mock()

        # Set xblock attribute and make score request
        self.xblock.has_score = True
        self._post_lti_score({
            "scoreGiven": 0,
            "gradingProgress": "FullyGraded",
        })

        # Check if publish grade was called
        self.xblock.set_user_module_score.assert_called_once()

        call_args = self.xblock.set_user_module_score.call_args.args
        self.assertEqual(call_args, ('user_mock', 0, 1, 'This is exceptional work.'))

    def test_grade_publish_score_bigger_than_maximum(self):
        """
        Test when given score is bigger than maximum score.
        """
        # Return block bypassing LMS API
        self._compat_mock.load_block_as_user.return_value = self.xblock
        self._compat_mock.get_user_from_external_user_id.return_value = 'user_mock'
        self.xblock.set_user_module_score = Mock()

        # Set block as graded
        self.xblock.has_score = True

        # Post and retrieve score object
        self._post_lti_score({
            "scoreGiven": 110,
            "scoreMaximum": 100,
            "comment": "comment",
        })

        # Check that the function was called as expected
        # and that the correct variables were passed as arguments
        self.xblock.set_user_module_score.assert_called_once()
        call_args = self.xblock.set_user_module_score.call_args.args
        self.assertEqual(call_args, ('user_mock', 1, 1, 'comment'))

    def test_exception_logging_on_grade_publish(self):
        """
        Check that the catch-all exception logging on the grade publish works as expected.
        """
        class LmsException(Exception):
            pass

        # Set block as graded
        self.xblock.has_score = True
        self.xblock.runtime.publish.side_effect = LmsException

        # Return block bypassing LMS API
        self._compat_mock.load_block_as_user.return_value = self.xblock

        # Check that the except statement catches the exception
        with self.assertRaises(LmsException):
            self._post_lti_score()

    @patch('lti_consumer.lti_xblock.timezone')
    def test_xblock_grade_publish_passed_due_date(self, timezone_patcher):
        """
        Test grade publish after due date. Grade shouldn't publish
        """
        self.xblock.set_user_module_score = Mock()
        timezone_patcher.now.return_value = timezone.now() + timedelta(days=30)

        self._post_lti_score()

        # Check that the block wasn't set if due date is past
        self._compat_mock.load_block_as_user.assert_called_once()
        self._compat_mock.get_user_from_external_user_id.assert_not_called()
        self.xblock.set_user_module_score.assert_not_called()

    @patch('lti_consumer.lti_xblock.timezone')
    def test_xblock_grade_publish_accept_passed_due_date(self, timezone_patcher):
        """
        Test grade publish after due date when accept_grades_past_due is True. Grade should publish.
        """
        # Return block bypassing LMS API
        self._compat_mock.load_block_as_user.return_value = self.xblock
        self._compat_mock.get_user_from_external_user_id.return_value = 'user_mock'
        self.xblock.set_user_module_score = Mock()

        # Change block attribute
        self.xblock.has_score = True
        self.xblock.accept_grades_past_due = True

        # Try sending grade after due date
        timezone_patcher.now.return_value = timezone.now() + timedelta(days=30)
        self._post_lti_score()

        # Check that the grade is published
        self.xblock.set_user_module_score.assert_called_once()
        call_args = self.xblock.set_user_module_score.call_args.args
        self.assertEqual(call_args, ('user_mock', 0.83, 1, 'This is exceptional work.'))

    def test_create_multiple_scores_with_multiple_users(self):
        """
        Test the LTI AGS LineItem Score Creation on the same LineItem for different users.
        """
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/score')

        # Create Score
        response = self.client.post(
            self.scores_endpoint,
            data=json.dumps({
                "timestamp": self.early_timestamp,
                "scoreGiven": 21,
                "scoreMaximum": 100,
                "comment": "This is exceptional work.",
                "activityProgress": LtiAgsScore.INITIALIZED,
                "gradingProgress": LtiAgsScore.NOT_READY,
                "userId": self.primary_user_id
            }),
            content_type="application/vnd.ims.lis.v1.score+json",
        )

        self.assertEqual(LtiAgsScore.objects.all().count(), 1)
        self.assertEqual(response.status_code, 201)

        # Create 2nd Score with same timestamp, but different data
        response = self.client.post(
            self.scores_endpoint,
            data=json.dumps({
                "timestamp": self.early_timestamp,
                "scoreGiven": 83,
                "scoreMaximum": 100,
                "comment": "This is exceptional work.",
                "activityProgress": LtiAgsScore.COMPLETED,
                "gradingProgress": LtiAgsScore.FULLY_GRADED,
                "userId": self.secondary_user_id
            }),
            content_type="application/vnd.ims.lis.v1.score+json",
        )

        self.assertEqual(LtiAgsScore.objects.all().count(), 2)
        self.assertEqual(response.status_code, 201)

        # Check db record contents
        # Score for primary user
        primary_user_score = LtiAgsScore.objects.get(line_item=self.line_item, user_id=self.primary_user_id)
        self.assertEqual(primary_user_score.line_item.id, self.line_item.id)
        self.assertEqual(primary_user_score.timestamp.isoformat(), self.early_timestamp)
        self.assertEqual(primary_user_score.score_given, 21.0)
        self.assertEqual(primary_user_score.score_maximum, 100.0)
        self.assertEqual(primary_user_score.activity_progress, LtiAgsScore.INITIALIZED)
        self.assertEqual(primary_user_score.grading_progress, LtiAgsScore.NOT_READY)
        self.assertEqual(primary_user_score.user_id, self.primary_user_id)

        # Score for secondary user
        secondary_user_score = LtiAgsScore.objects.get(line_item=self.line_item, user_id=self.secondary_user_id)
        self.assertEqual(secondary_user_score.line_item.id, self.line_item.id)
        self.assertEqual(secondary_user_score.timestamp.isoformat(), self.early_timestamp)
        self.assertEqual(secondary_user_score.score_given, 83.0)
        self.assertEqual(secondary_user_score.score_maximum, 100.0)
        self.assertEqual(secondary_user_score.activity_progress, LtiAgsScore.COMPLETED)
        self.assertEqual(secondary_user_score.grading_progress, LtiAgsScore.FULLY_GRADED)
        self.assertEqual(secondary_user_score.user_id, self.secondary_user_id)

    def test_create_multiple_scores_with_later_timestamp(self):
        """
        Test the LTI AGS LineItem Score updating with a later timestamp updates the record.
        """
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/score')

        # Create Score
        response = self.client.post(
            self.scores_endpoint,
            data=json.dumps({
                "timestamp": self.early_timestamp,
                "scoreGiven": 21,
                "scoreMaximum": 100,
                "comment": "This is exceptional work.",
                "activityProgress": LtiAgsScore.INITIALIZED,
                "gradingProgress": LtiAgsScore.NOT_READY,
                "userId": self.primary_user_id
            }),
            content_type="application/vnd.ims.lis.v1.score+json",
        )

        self.assertEqual(LtiAgsScore.objects.all().count(), 1)
        self.assertEqual(response.status_code, 201)

        # Create 2nd Score with same timestamp, but different data
        response = self.client.post(
            self.scores_endpoint,
            data=json.dumps({
                "timestamp": self.late_timestamp,
                "scoreGiven": 83,
                "scoreMaximum": 100,
                "comment": "This is exceptional work.",
                "activityProgress": LtiAgsScore.COMPLETED,
                "gradingProgress": LtiAgsScore.FULLY_GRADED,
                "userId": self.primary_user_id
            }),
            content_type="application/vnd.ims.lis.v1.score+json",
        )

        self.assertEqual(LtiAgsScore.objects.all().count(), 1)
        self.assertEqual(response.status_code, 201)

        # Check db record contents
        score = LtiAgsScore.objects.get(line_item=self.line_item, user_id=self.primary_user_id)
        self.assertEqual(score.line_item.id, self.line_item.id)
        self.assertEqual(score.timestamp.isoformat(), self.late_timestamp)
        self.assertEqual(score.score_given, 83.0)
        self.assertEqual(score.score_maximum, 100.0)
        self.assertEqual(score.activity_progress, LtiAgsScore.COMPLETED)
        self.assertEqual(score.grading_progress, LtiAgsScore.FULLY_GRADED)
        self.assertEqual(score.user_id, self.primary_user_id)

    def test_create_multiple_scores_with_same_timestamp(self):
        """
        Test the LTI AGS LineItem Score updating with an existing timestamp fails to update the record.
        """
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/score')

        # Create Score
        response = self.client.post(
            self.scores_endpoint,
            data=json.dumps({
                "timestamp": self.early_timestamp,
                "scoreGiven": 21,
                "scoreMaximum": 100,
                "comment": "This is exceptional work.",
                "activityProgress": LtiAgsScore.INITIALIZED,
                "gradingProgress": LtiAgsScore.NOT_READY,
                "userId": self.primary_user_id
            }),
            content_type="application/vnd.ims.lis.v1.score+json",
        )

        self.assertEqual(LtiAgsScore.objects.all().count(), 1)
        self.assertEqual(response.status_code, 201)

        # Create 2nd Score with same timestamp, but different data
        response = self.client.post(
            self.scores_endpoint,
            data=json.dumps({
                "timestamp": self.early_timestamp,
                "scoreGiven": 83,
                "scoreMaximum": 100,
                "comment": "This is exceptional work.",
                "activityProgress": LtiAgsScore.COMPLETED,
                "gradingProgress": LtiAgsScore.FULLY_GRADED,
                "userId": self.primary_user_id
            }),
            content_type="application/vnd.ims.lis.v1.score+json",
        )

        self.assertEqual(LtiAgsScore.objects.all().count(), 1)
        self.assertEqual(response.status_code, 400)

        # Check db record contents are the original data
        score = LtiAgsScore.objects.get(line_item=self.line_item, user_id=self.primary_user_id)
        self.assertEqual(score.line_item.id, self.line_item.id)
        self.assertEqual(score.timestamp.isoformat(), self.early_timestamp)
        self.assertEqual(score.score_given, 21.0)
        self.assertEqual(score.score_maximum, 100.0)
        self.assertEqual(score.activity_progress, LtiAgsScore.INITIALIZED)
        self.assertEqual(score.grading_progress, LtiAgsScore.NOT_READY)
        self.assertEqual(score.user_id, self.primary_user_id)

    def test_create_second_score_with_earlier_timestamp(self):
        """
        Test the LTI AGS LineItem Score updating with an earlier timestamp fails to update the record.
        """
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/score')

        # Create Score
        response = self.client.post(
            self.scores_endpoint,
            data=json.dumps({
                "timestamp": self.late_timestamp,
                "scoreGiven": 21,
                "scoreMaximum": 100,
                "comment": "This is exceptional work.",
                "activityProgress": LtiAgsScore.INITIALIZED,
                "gradingProgress": LtiAgsScore.NOT_READY,
                "userId": self.primary_user_id
            }),
            content_type="application/vnd.ims.lis.v1.score+json",
        )

        self.assertEqual(LtiAgsScore.objects.all().count(), 1)
        self.assertEqual(response.status_code, 201)

        # Create 2nd Score with earlier timestamp, and different data
        response = self.client.post(
            self.scores_endpoint,
            data=json.dumps({
                "timestamp": self.early_timestamp,
                "scoreGiven": 83,
                "scoreMaximum": 100,
                "comment": "This is exceptional work.",
                "activityProgress": LtiAgsScore.COMPLETED,
                "gradingProgress": LtiAgsScore.FULLY_GRADED,
                "userId": self.primary_user_id
            }),
            content_type="application/vnd.ims.lis.v1.score+json",
        )

        self.assertEqual(LtiAgsScore.objects.all().count(), 1)
        self.assertEqual(response.status_code, 400)

        # Check db record contents are the original data
        score = LtiAgsScore.objects.get(line_item=self.line_item, user_id=self.primary_user_id)
        self.assertEqual(score.line_item.id, self.line_item.id)
        self.assertEqual(score.timestamp.isoformat(), self.late_timestamp)
        self.assertEqual(score.score_given, 21.0)
        self.assertEqual(score.score_maximum, 100.0)
        self.assertEqual(score.activity_progress, LtiAgsScore.INITIALIZED)
        self.assertEqual(score.grading_progress, LtiAgsScore.NOT_READY)
        self.assertEqual(score.user_id, self.primary_user_id)

    def test_create_score_with_missing_score_maximum(self):
        """
        Test invalid request with missing scoreMaximum.
        """
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/score')

        # Create invalid Score
        response = self.client.post(
            self.scores_endpoint,
            data=json.dumps({
                "timestamp": self.late_timestamp,
                "scoreGiven": 21,
                "comment": "This is exceptional work.",
                "activityProgress": LtiAgsScore.INITIALIZED,
                "gradingProgress": LtiAgsScore.NOT_READY,
                "userId": self.primary_user_id
            }),
            content_type="application/vnd.ims.lis.v1.score+json",
        )

        self.assertEqual(LtiAgsScore.objects.all().count(), 0)
        self.assertEqual(response.status_code, 400)
        assert 'scoreMaximum' in response.data.keys()

    def test_create_score_with_zero_score_maximum(self):
        """
        Test invalid request with `scoreMaximum: 0` -- present, but not a usable denominator.

        Distinct from `test_create_score_with_missing_score_maximum`: `scoreMaximum` here is not
        absent, so `validate_scoreMaximum` must reject it via an explicit `value <= 0` check
        rather than the `value is None` check alone, and report the more accurate "must be a
        positive number" message rather than "is a required field".
        """
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/score')

        response = self.client.post(
            self.scores_endpoint,
            data=json.dumps({
                "timestamp": self.late_timestamp,
                "scoreGiven": 0,
                "scoreMaximum": 0,
                "comment": "This is exceptional work.",
                "activityProgress": LtiAgsScore.INITIALIZED,
                "gradingProgress": LtiAgsScore.NOT_READY,
                "userId": self.primary_user_id
            }),
            content_type="application/vnd.ims.lis.v1.score+json",
        )

        self.assertEqual(LtiAgsScore.objects.all().count(), 0)
        self.assertEqual(response.status_code, 400)
        assert 'scoreMaximum' in response.data.keys()
        assert 'positive number' in str(response.data['scoreMaximum'])

    def test_create_score_with_negative_score_maximum(self):
        """
        Test invalid request with a negative `scoreMaximum`.

        A negative value passed master's truthiness check and reached the model, where
        `MinValueValidator(0)` raised a Django `ValidationError` that DRF does not convert,
        so it escaped the view as a 500. The `value <= 0` check rejects it as a 400.
        """
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/score')

        response = self.client.post(
            self.scores_endpoint,
            data=json.dumps({
                "timestamp": self.late_timestamp,
                "scoreGiven": 10,
                "scoreMaximum": -5,
                "comment": "This is exceptional work.",
                "activityProgress": LtiAgsScore.INITIALIZED,
                "gradingProgress": LtiAgsScore.NOT_READY,
                "userId": self.primary_user_id
            }),
            content_type="application/vnd.ims.lis.v1.score+json",
        )

        self.assertEqual(LtiAgsScore.objects.all().count(), 0)
        self.assertEqual(response.status_code, 400)
        assert 'positive number' in str(response.data['scoreMaximum'])

    def test_erase_score(self):
        """
        Test erasing LTI AGS Scores by omitting scoreGiven and scoreMaximum.
        """
        # Have a score already existing
        LtiAgsScore.objects.create(
            line_item=self.line_item,
            timestamp=self.early_timestamp,
            score_given=25,
            score_maximum=100,
            comment="This is exceptional work.",
            activity_progress=LtiAgsScore.COMPLETED,
            grading_progress=LtiAgsScore.FULLY_GRADED,
            user_id=self.primary_user_id
        )

        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/score')

        # Erase Score
        response = self.client.post(
            self.scores_endpoint,
            data=json.dumps({
                "timestamp": self.late_timestamp,
                "comment": None,
                "activityProgress": LtiAgsScore.INITIALIZED,
                "gradingProgress": LtiAgsScore.NOT_READY,
                "userId": self.primary_user_id
            }),
            content_type="application/vnd.ims.lis.v1.score+json",
        )

        self.assertEqual(LtiAgsScore.objects.all().count(), 1)
        self.assertEqual(response.status_code, 201)

        # The serializer replaces `+00:00` with `Z`
        response_timestamp = self.late_timestamp.replace('+00:00', 'Z')
        self.assertEqual(
            response.data,
            {
                "timestamp": response_timestamp,
                "scoreGiven": None,
                "scoreMaximum": None,
                "comment": None,
                "activityProgress": LtiAgsScore.INITIALIZED,
                "gradingProgress": LtiAgsScore.NOT_READY,
                "userId": self.primary_user_id
            }
        )

        # Check db record contents (because we don't delete the record, just blank it out)
        score = LtiAgsScore.objects.get(line_item=self.line_item, user_id=self.primary_user_id)
        self.assertEqual(score.line_item.id, self.line_item.id)
        self.assertEqual(score.timestamp.isoformat(), self.late_timestamp)
        self.assertEqual(score.score_given, None)
        self.assertEqual(score.score_maximum, None)
        self.assertEqual(score.activity_progress, LtiAgsScore.INITIALIZED)
        self.assertEqual(score.grading_progress, LtiAgsScore.NOT_READY)
        self.assertEqual(score.user_id, self.primary_user_id)


class LtiAgsViewSetResultsTests(LtiAgsLineItemViewSetTestCase):
    """
    Test `LtiAgsLineItemViewset` Results retrieval requests/responses.
    """

    def setUp(self):
        super().setUp()

        # Create LineItem
        self.line_item = LtiAgsLineItem.objects.create(
            lti_configuration=self.lti_config,
            resource_id="test",
            resource_link_id=self.xblock.scope_ids.usage_id,
            label="test label",
            score_maximum=100
        )

        self.early_timestamp = "2020-01-01T18:54:36.736000+00:00"
        self.middle_timestamp = "2021-01-01T18:54:36.736000+00:00"
        self.late_timestamp = "2022-01-01T18:54:36.736000+00:00"

        # Create Scores
        self.primary_user_id = "primary"
        LtiAgsScore.objects.create(
            line_item=self.line_item,
            timestamp=self.late_timestamp,
            score_given=83,
            score_maximum=100,
            comment="This is exceptional work.",
            activity_progress=LtiAgsScore.COMPLETED,
            grading_progress=LtiAgsScore.FULLY_GRADED,
            user_id=self.primary_user_id
        )

        self.secondary_user_id = "secondary"
        LtiAgsScore.objects.create(
            line_item=self.line_item,
            timestamp=self.middle_timestamp,
            score_given=25,
            score_maximum=100,
            comment="This is not great work.",
            activity_progress=LtiAgsScore.COMPLETED,
            grading_progress=LtiAgsScore.FULLY_GRADED,
            user_id=self.secondary_user_id
        )

        self.empty_score_user_id = "empty_score_user"
        LtiAgsScore.objects.create(
            line_item=self.line_item,
            timestamp=self.early_timestamp,
            score_given=None,
            score_maximum=None,
            comment=None,
            activity_progress=LtiAgsScore.INITIALIZED,
            grading_progress=LtiAgsScore.NOT_READY,
            user_id=self.empty_score_user_id
        )

        # LineItem endpoint
        self.lineitem_endpoint = reverse(
            'lti_consumer:lti-ags-view-detail',
            kwargs={
                "lti_config_id": self.lti_config.id,
                "pk": self.line_item.id
            }
        )

        # Results endpoint
        self.results_endpoint = reverse(
            'lti_consumer:lti-ags-view-results',
            kwargs={
                "lti_config_id": self.lti_config.id,
                "pk": self.line_item.id
            }
        )

    def test_retrieve_results(self):
        """
        Test the LTI AGS LineItem Result Retrieval.
        """
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/result.readonly')

        # Create Score
        response = self.client.get(self.results_endpoint)
        response_with_trailing_slash = self.client.get(self.results_endpoint + '/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response_with_trailing_slash.status_code, 200)

        # There should be 2 results (not include the empty score user's result)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(len(response_with_trailing_slash.data), 2)

        # Check the data
        primary_user_results_endpoint = reverse(
            'lti_consumer:lti-ags-view-results',
            kwargs={
                "lti_config_id": self.lti_config.id,
                "pk": self.line_item.id,
                "user_id": self.primary_user_id
            }
        )
        secondary_user_results_endpoint = reverse(
            'lti_consumer:lti-ags-view-results',
            kwargs={
                "lti_config_id": self.lti_config.id,
                "pk": self.line_item.id,
                "user_id": self.secondary_user_id
            }
        )
        self.assertEqual(
            [dict(d) for d in response.data],
            [
                {
                    "id": "http://testserver" + primary_user_results_endpoint,
                    "scoreOf": "http://testserver" + self.lineitem_endpoint,
                    "userId": self.primary_user_id,
                    "resultScore": 83.0,
                    "resultMaximum": 100.0,
                    "comment": "This is exceptional work."
                },
                {
                    "id": "http://testserver" + secondary_user_results_endpoint,
                    "scoreOf": "http://testserver" + self.lineitem_endpoint,
                    "userId": self.secondary_user_id,
                    "resultScore": 25.0,
                    "resultMaximum": 100.0,
                    "comment": "This is not great work."
                }
            ]
        )

    def test_retrieve_results_for_user_id(self):
        """
        Test the LTI AGS LineItem Result Retrieval for a single user.
        """
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/result.readonly')

        results_user_endpoint = reverse(
            'lti_consumer:lti-ags-view-results',
            kwargs={
                "lti_config_id": self.lti_config.id,
                "pk": self.line_item.id,
                "user_id": self.secondary_user_id
            }
        )

        results_user_endpoint_with_trailing_slash = results_user_endpoint + '/'

        # Request results with userId
        response = self.client.get(results_user_endpoint, data={"userId": self.secondary_user_id})
        response_with_trailing_slash = self.client.get(
            results_user_endpoint_with_trailing_slash,
            data={"userId": self.secondary_user_id},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response_with_trailing_slash.status_code, 200)

        # There should be 1 result for that user
        self.assertEqual(len(response.data), 1)
        self.assertEqual(len(response_with_trailing_slash.data), 1)
        self.assertEqual(response.data[0]['userId'], self.secondary_user_id)
        self.assertEqual(response_with_trailing_slash.data[0]['userId'], self.secondary_user_id)

    def test_retrieve_results_with_limit(self):
        """
        Test the LTI AGS LineItem Result Retrieval with record limit.
        """
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/result.readonly')

        # Request results with limit
        response = self.client.get(self.results_endpoint, data={"limit": 1})

        self.assertEqual(response.status_code, 200)

        # There should be 1 results, and it should be the one with the latest timestamp
        # Since the AGS Result Service format does not return a timestamp, the only
        # way to know which record should be returned is to compare against a known
        # value from the records created in the `setUp`. In this case, the
        # `primary_user_id` was assigned to the record with the `late_timestamp`
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['userId'], self.primary_user_id)

    def test_results_serializer_id_includes_user_id_separator(self):
        """
        Test that the results serializer builds a valid URL for a user-specific result.
        """
        self._set_lti_token('https://purl.imsglobal.org/spec/lti-ags/scope/result.readonly')

        results_user_endpoint = reverse(
            'lti_consumer:lti-ags-view-results',
            kwargs={
                "lti_config_id": self.lti_config.id,
                "pk": self.line_item.id,
                "user_id": self.secondary_user_id,
            }
        )

        response = self.client.get(results_user_endpoint, data={"userId": self.secondary_user_id})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            response.data[0]['id'],
            (
                f'http://testserver/lti_consumer/v1/lti/{self.lti_config.id}/lti-ags'
                f'/{self.line_item.id}/results/{self.secondary_user_id}'
            ),
        )
