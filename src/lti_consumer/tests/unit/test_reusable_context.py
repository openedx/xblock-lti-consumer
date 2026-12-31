"""Direct tests for the reusable Creation Context policy.

One journey per user-visible outcome: context normalization, create/assignment
authority, manage authority, ineligible refusal and database-backed visibility.
Only the platform fact seams are faked; the policy, the queryset and the visibility
journeys run against the real database.
"""

from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils.translation import gettext_lazy
from opaque_keys.edx.keys import CourseKey

from lti_consumer.exceptions import ReusableConfigurationError
from lti_consumer.models import ReusableLtiConfiguration
from lti_consumer.reusable_context import CreationContext, CreationContextPolicy

COURSE_KEY = 'course-v1:Org+Course+Run'
OTHER_KEY = 'course-v1:Other+Course+Run'
CCX_KEY = 'ccx-v1:Org+Course+Run+ccx@1'
REGISTRY_PATCH = 'lti_consumer.plugin.compat.get_active_organizations'
COURSE_ACCESS_PATCH = 'lti_consumer.plugin.compat.get_studio_accessible_course_keys'
COURSE_MANAGE_PATCH = 'lti_consumer.plugin.compat.user_can_manage_course_configurations'
COURSE_NAMES_PATCH = 'lti_consumer.plugin.compat.get_course_display_names'
ORGANIZATION_NAMES_PATCH = 'lti_consumer.plugin.compat.get_organization_display_names'
GLOBAL_STAFF_PATCH = 'lti_consumer.plugin.compat.user_is_global_staff'

#: Every platform fact the policy may read; an ineligible actor must reach none of them.
PLATFORM_PATCHES = (
    GLOBAL_STAFF_PATCH, REGISTRY_PATCH, COURSE_MANAGE_PATCH, COURSE_ACCESS_PATCH,
    COURSE_NAMES_PATCH, ORGANIZATION_NAMES_PATCH,
)
INELIGIBLE_MESSAGE = 'must not be read for an ineligible actor'


def actor(is_superuser=False, is_staff=False, is_authenticated=True, is_active=True):
    """Return a minimal actor with the flags the policy reads."""
    return SimpleNamespace(
        is_authenticated=is_authenticated,
        is_active=is_active,
        is_superuser=is_superuser,
        is_staff=is_staff,
    )


def global_staff_actors():
    """Return a non-superuser Global Staff actor and a superuser, for subTest coverage."""
    return (('global staff', actor(is_staff=True)), ('superuser', actor(is_superuser=True)))


def denied_actors():
    """Return actors that are not both authenticated and active, including staff look-alikes."""
    return (
        ('inactive', actor(is_active=False)),
        ('inactive global staff', actor(is_staff=True, is_active=False)),
        ('inactive superuser', actor(is_superuser=True, is_active=False)),
        ('anonymous but active', actor(is_authenticated=False, is_active=True)),
        ('anonymous', actor(is_authenticated=False, is_active=False)),
        ('flags absent', SimpleNamespace()),
    )


INELIGIBLE_CONTEXTS = (
    None,
    [],
    {},
    {'type': 'library', 'key': 'lib'},
    {'type': 'site', 'key': 'anything'},
    {'type': 'site'},
    {'type': 'organization', 'key': 'org'},
    {'type': 'organization', 'key': '   '},
    {'type': 'course', 'key': 'not-a-course'},
    {'type': 'course', 'key': COURSE_KEY},
    {'type': 'course', 'key': CCX_KEY},
    {'type': 'course'},
)

INELIGIBLE_CONFIGURATIONS = (
    ('course', COURSE_KEY),
    ('course', CCX_KEY),
    ('course', OTHER_KEY),
    ('course', ''),
    ('organization', 'org'),
    ('site', ''),
    (None, None),
    (None, COURSE_KEY),
    ('library', 'lib'),
)


class GlobalStaffPatchMixin:
    """Patch the platform role seam; the canonical helper is covered by compat tests."""

    def setUp(self):
        super().setUp()
        patcher = patch(
            GLOBAL_STAFF_PATCH,
            side_effect=lambda user: bool(user and (user.is_superuser or user.is_staff)),
        )
        patcher.start()
        self.addCleanup(patcher.stop)


class NoPlatformFactsMixin:
    """Fail loudly if any platform fact is read while the block runs."""

    @contextmanager
    def no_platform_facts(self):
        """Patch every platform seam and assert none of them is reached."""
        with ExitStack() as stack:
            seams = {target: stack.enter_context(patch(target)) for target in PLATFORM_PATCHES}
            for target, seam in seams.items():
                seam.side_effect = AssertionError(f'{target} {INELIGIBLE_MESSAGE}')
            yield
            for target, seam in seams.items():
                self.assertFalse(seam.called, f'{target} {INELIGIBLE_MESSAGE}')


def organization(short_name):
    return {'short_name': short_name}


class ReusableConfigurationErrorTests(SimpleTestCase):
    """The shared error seam other modules construct and adapters translate."""

    def test_category_field_and_messages_are_normalized(self):
        error = ReusableConfigurationError('conflict', 'Already exists', field='name')
        self.assertEqual(error.category, 'conflict')
        self.assertEqual(error.field, 'name')
        self.assertEqual(error.messages, ['Already exists'])
        self.assertIsInstance(error.messages, list)
        self.assertIsInstance(error.messages[0], str)

        sequence = ReusableConfigurationError('invalid', ('one', 'two'))
        self.assertEqual(sequence.messages, ['one', 'two'])
        self.assertIsNone(sequence.field)

        lazy = ReusableConfigurationError('invalid', gettext_lazy('Translated'))
        self.assertEqual(lazy.messages, ['Translated'])
        self.assertIsInstance(lazy.messages[0], str)


class CreationContextShapeTests(GlobalStaffPatchMixin, SimpleTestCase):
    """Context shape and normalization, before any authority decision."""

    REGISTRY = [organization('MyOrg')]

    def authorize(self, raw_context, user=None, registry=None):
        with patch(REGISTRY_PATCH, return_value=self.REGISTRY if registry is None else registry):
            return CreationContextPolicy(user or actor(is_staff=True)).authorize_creation(raw_context)

    def test_invalid_shapes_are_addressed_to_context_members(self):
        invalid = (
            (None, 'context'),
            ({}, 'context.type'),
            ({'type': 'library', 'key': 'lib'}, 'context.type'),
            ({'type': 'site', 'key': 'anything'}, 'context.key'),
            ({'type': 'site', 'extra': 'member'}, 'context'),
            ({'type': 'site', 'scope': {'course_keys': [COURSE_KEY]}}, 'context'),
            ({'type': 'course'}, 'context.key'),
            ({'type': 'course', 'key': '   '}, 'context.key'),
            ({'type': 'course', 'key': 'not-a-course'}, 'context.key'),
            ({'type': 'course', 'key': 'course-v1:Version@1234'}, 'context.key'),
            ({'type': 'course', 'key': 'library-v1:Org+Library'}, 'context.key'),
            ({'type': 'organization'}, 'context.key'),
            ({'type': 'organization', 'key': 'o' * 256}, 'context.key'),
            ({'type': 'course', 'key': f'course-v1:{"O" * 250}+Course+Run'}, 'context.key'),
            ([{'type': 'site'}], 'context'),
        )
        for raw_context, field in invalid:
            with self.subTest(raw_context=raw_context):
                with self.assertRaises(ReusableConfigurationError) as caught:
                    self.authorize(raw_context)
                self.assertEqual(caught.exception.category, 'invalid')
                self.assertEqual(caught.exception.field, field)

        # Shape is settled before authority: an ordinary actor is refused for shape alone.
        policy = CreationContextPolicy(actor())
        with patch(REGISTRY_PATCH) as registry, patch(COURSE_MANAGE_PATCH) as can_manage_course:
            with self.assertRaises(ReusableConfigurationError) as caught:
                policy.authorize_creation({'type': 'organization', 'key': '   '})
        self.assertEqual(caught.exception.category, 'invalid')
        registry.assert_not_called()
        can_manage_course.assert_not_called()

    def test_valid_contexts_are_canonicalized(self):
        self.assertEqual(
            self.authorize({'type': 'course', 'key': f'  {COURSE_KEY}+branch@draft  '}),
            CreationContext(type='course', key=COURSE_KEY),
        )
        self.assertEqual(
            self.authorize({'type': 'course', 'key': CCX_KEY}),
            CreationContext(type='course', key=CCX_KEY),
        )
        self.assertEqual(
            self.authorize({'type': 'organization', 'key': '  MYORG  '}),
            CreationContext(type='organization', key='myorg'),
        )
        site = self.authorize({'type': 'site'})
        self.assertEqual(site, CreationContext(type='site'))
        self.assertEqual(site.key, '')


class CreationContextAuthorityTests(GlobalStaffPatchMixin, SimpleTestCase):
    """Authority decides before the organization registry is read."""

    def test_non_staff_contexts_are_forbidden_before_any_platform_read(self):
        for label, raw_context in (
            ('organization', {'type': 'organization', 'key': 'Org'}),
            ('site', {'type': 'site'}),
        ):
            with self.subTest(context=label):
                with patch(REGISTRY_PATCH) as registry:
                    with self.assertRaises(ReusableConfigurationError) as caught:
                        CreationContextPolicy(actor()).authorize_creation(raw_context)
                self.assertEqual(caught.exception.category, 'forbidden')
                registry.assert_not_called()

        policy = CreationContextPolicy(actor(is_authenticated=False))
        with patch(COURSE_MANAGE_PATCH) as can_manage_course, patch(REGISTRY_PATCH) as registry:
            for raw_context in (
                {'type': 'course', 'key': COURSE_KEY},
                {'type': 'organization', 'key': 'org'},
                {'type': 'site'},
            ):
                with self.subTest(anonymous_context=raw_context.get('type')):
                    with self.assertRaises(ReusableConfigurationError) as caught:
                        policy.authorize_creation(raw_context)
                    self.assertEqual(caught.exception.category, 'forbidden')
        can_manage_course.assert_not_called()
        registry.assert_not_called()

    def test_course_create_requires_course_permission_unless_global_staff(self):
        user = actor()
        with patch(COURSE_MANAGE_PATCH, return_value=False) as can_manage_course, patch(REGISTRY_PATCH) as registry:
            with self.assertRaises(ReusableConfigurationError) as caught:
                CreationContextPolicy(user).authorize_creation({'type': 'course', 'key': COURSE_KEY})
        self.assertEqual(caught.exception.category, 'forbidden')
        # The permission is asked about the canonical key, never the raw member.
        can_manage_course.assert_called_once_with(user, CourseKey.from_string(COURSE_KEY))
        registry.assert_not_called()

        with patch(COURSE_MANAGE_PATCH) as can_manage_course:
            with self.assertRaises(ReusableConfigurationError) as caught:
                CreationContextPolicy(actor()).authorize_creation({'type': 'course', 'key': CCX_KEY})
        self.assertEqual(caught.exception.category, 'forbidden')
        can_manage_course.assert_not_called()

        for label, staff_user in global_staff_actors():
            with self.subTest(actor=label):
                with patch(COURSE_MANAGE_PATCH) as can_manage_course:
                    policy = CreationContextPolicy(staff_user)
                    self.assertEqual(
                        policy.authorize_creation({'type': 'course', 'key': COURSE_KEY}),
                        CreationContext(type='course', key=COURSE_KEY),
                    )
                    self.assertEqual(
                        policy.authorize_creation({'type': 'course', 'key': CCX_KEY}),
                        CreationContext(type='course', key=CCX_KEY),
                    )
                can_manage_course.assert_not_called()

    def test_organization_create_requires_global_staff_and_a_unique_active_entry(self):
        for label, user in global_staff_actors():
            with self.subTest(actor=label):
                with patch(REGISTRY_PATCH, return_value=[organization('Org')]):
                    policy = CreationContextPolicy(user)
                    self.assertEqual(
                        policy.authorize_creation({'type': 'organization', 'key': '  ORG  '}),
                        CreationContext(type='organization', key='org'),
                    )
                    self.assertEqual(policy.authorize_creation({'type': 'site'}), CreationContext(type='site'))

        for registry in ([organization('Other')], [organization('Org'), organization('ORG')]):
            with self.subTest(registry=registry):
                with patch(REGISTRY_PATCH, return_value=registry):
                    with self.assertRaises(ReusableConfigurationError) as caught:
                        CreationContextPolicy(actor(is_staff=True)).authorize_creation(
                            {'type': 'organization', 'key': 'org'}
                        )
                self.assertEqual(caught.exception.category, 'invalid')
                self.assertEqual(caught.exception.field, 'context.key')


class CreationContextManageTests(GlobalStaffPatchMixin, SimpleTestCase):
    """can_manage semantics and registry independence."""

    @staticmethod
    def configuration(context_type='course', context_key=COURSE_KEY):
        return SimpleNamespace(context_type=context_type, context_key=context_key)

    def test_course_manage_requires_course_permission_unless_global_staff(self):
        user = actor()
        with patch(
            COURSE_MANAGE_PATCH, side_effect=lambda user_, key: key == CourseKey.from_string(COURSE_KEY),
        ) as can_manage_course:
            policy = CreationContextPolicy(user)
            self.assertTrue(policy.can_manage(self.configuration(context_key=COURSE_KEY)))
            self.assertFalse(policy.can_manage(self.configuration(context_key=OTHER_KEY)))
        self.assertTrue(can_manage_course.called)

        with patch(COURSE_MANAGE_PATCH) as can_manage_course:
            policy = CreationContextPolicy(actor())
            self.assertFalse(policy.can_manage(self.configuration(context_key='')))
            self.assertFalse(policy.can_manage(self.configuration(context_key='not-a-course')))
            self.assertFalse(policy.can_manage(self.configuration(context_key=CCX_KEY)))
        can_manage_course.assert_not_called()

        for label, staff_user in global_staff_actors():
            with self.subTest(actor=label):
                with patch(COURSE_MANAGE_PATCH) as can_manage_course:
                    policy = CreationContextPolicy(staff_user)
                    self.assertTrue(policy.can_manage(self.configuration(context_key=COURSE_KEY)))
                    self.assertTrue(policy.can_manage(self.configuration(context_key=CCX_KEY)))
                can_manage_course.assert_not_called()

    def test_non_course_manage_is_global_staff_only_and_keeps_the_stored_context(self):
        with patch(REGISTRY_PATCH) as registry, patch(COURSE_MANAGE_PATCH) as can_manage_course:
            for label, staff_user in global_staff_actors():
                policy = CreationContextPolicy(staff_user)
                with self.subTest(actor=label):
                    self.assertTrue(policy.can_manage(self.configuration('organization', 'org')))
                    self.assertTrue(policy.can_manage(self.configuration('site', '')))
                    # A converted row with no context waits for a Global Staff first assignment.
                    self.assertTrue(policy.can_manage(self.configuration(None, None)))
            user_policy = CreationContextPolicy(actor())
            self.assertFalse(user_policy.can_manage(self.configuration('organization', 'org')))
            self.assertFalse(user_policy.can_manage(self.configuration('site', '')))
            self.assertFalse(user_policy.can_manage(self.configuration('library', 'lib')))
            self.assertFalse(user_policy.can_manage(self.configuration(None, None)))
        registry.assert_not_called()
        # No role lookup exists for organization, site, unknown-type or unassigned rows.
        can_manage_course.assert_not_called()

        # A persisted organization is taken as stored: no registry, even after inactivation.
        policy = CreationContextPolicy(actor(is_staff=True))
        with patch(REGISTRY_PATCH, side_effect=AssertionError('registry must not be read')):
            self.assertTrue(policy.can_manage(self.configuration('organization', 'long-gone-org')))

    def test_assignment_requires_global_staff_and_normalizes_the_context(self):
        """Only Global Staff may assign, and the assigned context is canonical."""
        with patch(COURSE_MANAGE_PATCH) as can_manage_course:
            with self.assertRaises(ReusableConfigurationError) as caught:
                CreationContextPolicy(actor()).authorize_assignment({'type': 'course', 'key': COURSE_KEY})
        self.assertEqual(caught.exception.category, 'forbidden')
        can_manage_course.assert_not_called()

        for label, user in global_staff_actors():
            with self.subTest(actor=label):
                context = CreationContextPolicy(user).authorize_assignment({'type': 'course', 'key': COURSE_KEY})
                self.assertEqual(context, CreationContext(type='course', key=COURSE_KEY))

        with patch(REGISTRY_PATCH, return_value=[organization('Org')]):
            self.assertEqual(
                CreationContextPolicy(actor(is_staff=True)).authorize_assignment(
                    {'type': 'organization', 'key': ' ORG '},
                ),
                CreationContext(type='organization', key='org'),
            )


class CreationContextPolicyCacheTests(GlobalStaffPatchMixin, TestCase):
    """Lookups are cached per policy instance, so one request reads each fact once."""

    def test_platform_lookups_are_cached_per_policy_instance(self):
        user = actor()
        with patch(COURSE_MANAGE_PATCH, return_value=True) as can_manage_course:
            policy = CreationContextPolicy(user)
            course = SimpleNamespace(context_type='course', context_key=COURSE_KEY)
            self.assertTrue(policy.can_manage(course))
            # A branch-qualified copy of the same course is the same cache entry.
            self.assertTrue(policy.can_manage(
                SimpleNamespace(context_type='course', context_key=f'{COURSE_KEY}+branch@draft'),
            ))
            can_manage_course.assert_called_once_with(user, CourseKey.from_string(COURSE_KEY))
            CreationContextPolicy(user).can_manage(course)
            self.assertEqual(can_manage_course.call_count, 2)

        with patch(COURSE_ACCESS_PATCH, return_value=[CourseKey.from_string(COURSE_KEY)]) as course_access:
            policy = CreationContextPolicy(actor())
            policy.visible_configurations()
            policy.visible_configurations()
            course_access.assert_called_once()
            CreationContextPolicy(actor()).visible_configurations()
            self.assertEqual(course_access.call_count, 2)


class IneligibleActorTests(NoPlatformFactsMixin, GlobalStaffPatchMixin, SimpleTestCase):
    """An account that is not both authenticated and active reads no platform fact."""

    def test_ineligible_actors_are_forbidden_before_any_shape_or_platform_read(self):
        for label, user in denied_actors():
            for raw_context in INELIGIBLE_CONTEXTS:
                with self.subTest(actor=label, raw_context=raw_context), self.no_platform_facts():
                    with self.assertRaises(ReusableConfigurationError) as caught:
                        CreationContextPolicy(user).authorize_creation(raw_context)
                    self.assertEqual(caught.exception.category, 'forbidden')
                    self.assertIsNone(caught.exception.field)

                with self.subTest(actor=label, raw_context=raw_context, call='assignment'), \
                        self.no_platform_facts():
                    with self.assertRaises(ReusableConfigurationError) as caught:
                        CreationContextPolicy(user).authorize_assignment(raw_context)
                    self.assertEqual(caught.exception.category, 'forbidden')
                    self.assertIsNone(caught.exception.field)

    def test_ineligible_actors_cannot_manage_and_staff_flags_do_not_outrank(self):
        for label, user in denied_actors():
            for context_type, context_key in INELIGIBLE_CONFIGURATIONS:
                with self.subTest(actor=label, context_type=context_type), self.no_platform_facts():
                    configuration = SimpleNamespace(context_type=context_type, context_key=context_key)
                    self.assertFalse(CreationContextPolicy(user).can_manage(configuration))

            with self.subTest(actor=label, call='manage_site'):
                policy = CreationContextPolicy(user)
                with self.no_platform_facts():
                    self.assertFalse(policy.can_manage(SimpleNamespace(context_type='site', context_key='')))
                    self.assertFalse(policy.can_manage(SimpleNamespace(context_type=None, context_key=None)))
                    with self.assertRaises(ReusableConfigurationError) as caught:
                        policy.authorize_assignment({'type': 'site'})
                self.assertEqual(caught.exception.category, 'forbidden')

        # Eligibility fails closed: an absent account flag keeps no authority.
        subject = SimpleNamespace(is_authenticated=True, is_superuser=True, is_staff=True)
        policy = CreationContextPolicy(subject)
        with self.no_platform_facts():
            with self.assertRaises(ReusableConfigurationError) as caught:
                policy.authorize_creation({'type': 'site'})
            self.assertFalse(policy.can_manage(SimpleNamespace(context_type='site', context_key='')))
        self.assertEqual(caught.exception.category, 'forbidden')


class CreationContextPolicyVisibilityTests(GlobalStaffPatchMixin, TestCase):
    """Query-backed visibility: exact course, matching organization, site and denial."""

    def make_configuration(self, name, context_type='course', context_key=COURSE_KEY, version='lti_1p1'):
        """Create one configuration row directly for visibility tests."""
        return ReusableLtiConfiguration.objects.create(
            name=name,
            version=version,
            context_type=context_type,
            context_key=context_key,
        )

    def policy_with_courses(self, course_keys):
        patcher = patch(COURSE_ACCESS_PATCH, return_value=course_keys)
        patcher.start()
        self.addCleanup(patcher.stop)
        return CreationContextPolicy(actor())

    @staticmethod
    def visible_names(policy, **kwargs):
        return set(policy.visible_configurations(**kwargs).values_list('name', flat=True))

    def test_global_staff_sees_everything_and_course_filter_narrows_to_course_and_site(self):
        self.make_configuration('Selected')
        self.make_configuration('Other', context_key=OTHER_KEY)
        self.make_configuration('Organization', context_type='organization', context_key='org')
        self.make_configuration('Site', context_type='site', context_key='')
        for label, user in global_staff_actors():
            policy = CreationContextPolicy(user)
            with self.subTest(actor=label):
                self.assertEqual(self.visible_names(policy), {'Selected', 'Other', 'Organization', 'Site'})
                self.assertEqual(self.visible_names(policy, course_key=OTHER_KEY), {'Other', 'Site'})

    def test_actor_visibility_is_exact_course_matching_organization_and_site(self):
        self.make_configuration('Selected')
        self.make_configuration('Other', context_key=OTHER_KEY)
        self.make_configuration('Matching organization', context_type='organization', context_key='org')
        self.make_configuration('Other organization', context_type='organization', context_key='otherorg')
        self.make_configuration('Site', context_type='site', context_key='')
        self.make_configuration('CCX', context_key=CCX_KEY)
        # A copied row's stale raw key grants nothing until a Global Staff assignment.
        self.make_configuration('Copied', context_type=None, context_key=COURSE_KEY, version=None)

        policy = self.policy_with_courses([CourseKey.from_string(COURSE_KEY)])
        self.assertEqual(self.visible_names(policy), {'Selected', 'Matching organization', 'Site'})
        # A valid key the actor cannot reach yields nothing at all.
        self.assertEqual(self.visible_names(policy, course_key=OTHER_KEY), set())
        self.assertEqual(
            self.visible_names(policy, course_key=COURSE_KEY),
            {'Selected', 'Matching organization', 'Site'},
        )

        for label, user in global_staff_actors():
            with self.subTest(actor=label):
                self.assertEqual(
                    self.visible_names(CreationContextPolicy(user)),
                    {'Selected', 'Other', 'Matching organization', 'Other organization', 'Site', 'CCX', 'Copied'},
                )

    def test_no_accessible_courses_hides_site_contexts_too(self):
        self.make_configuration('Site', context_type='site', context_key='')
        self.assertEqual(self.visible_names(self.policy_with_courses([])), set())

    def test_membership_is_filtered_by_the_database(self):
        """The context predicates run in SQL, so a large table is never read whole."""
        self.make_configuration('Selected')
        self.make_configuration('Other', context_key=OTHER_KEY)
        self.make_configuration('Organization', context_type='organization', context_key='org')
        self.make_configuration('Site', context_type='site', context_key='')
        policy = self.policy_with_courses([CourseKey.from_string(COURSE_KEY)])

        with CaptureQueriesContext(connection) as built:
            queryset = policy.visible_configurations()
        self.assertEqual(len(built.captured_queries), 0, 'building the queryset must not query')

        with CaptureQueriesContext(connection) as captured:
            names = set(queryset.values_list('name', flat=True))
        self.assertEqual(names, {'Selected', 'Organization', 'Site'})
        # One query, not one per visible row.
        self.assertEqual(len(captured.captured_queries), 1)

    def test_malformed_requested_course_key_is_an_addressed_invalid_error(self):
        policy = CreationContextPolicy(actor(is_staff=True))
        for course_key in ('not-a-course', 'course-v1:Version@1234', 'library-v1:Org+Library'):
            with self.subTest(course_key=course_key):
                with self.assertRaises(ReusableConfigurationError) as caught:
                    policy.visible_configurations(course_key=course_key)
                self.assertEqual(caught.exception.category, 'invalid')
                self.assertEqual(caught.exception.field, 'course_key')
                self.assertIsInstance(caught.exception.messages, list)

    def test_malformed_platform_keys_are_skipped_or_fail_closed(self):
        self.make_configuration('Selected')
        self.make_configuration('Other', context_key=OTHER_KEY)
        # A malformed entry is skipped and the valid keys still apply.
        policy = self.policy_with_courses(['not-a-course', CourseKey.from_string(COURSE_KEY)])
        self.assertEqual(self.visible_names(policy), {'Selected'})
        # An all-malformed catalog fails closed rather than opening up, site rows included.
        self.make_configuration('Site', context_type='site', context_key='')
        self.assertEqual(self.visible_names(self.policy_with_courses(['not-a-course'])), set())


class ContextDisplayNameTests(NoPlatformFactsMixin, SimpleTestCase):
    """Display names batch trusted metadata only for the already-visible scope keys."""

    def test_visible_context_names_batch_course_and_org_metadata(self):
        rows = [
            SimpleNamespace(context_type='course', context_key=COURSE_KEY),
            SimpleNamespace(context_type='course', context_key=OTHER_KEY),
            SimpleNamespace(context_type='organization', context_key='org'),
            SimpleNamespace(context_type='organization', context_key='SomeOrg'),
            SimpleNamespace(context_type='organization', context_key='missingorg'),
            SimpleNamespace(context_type='site', context_key=''),
            SimpleNamespace(context_type=None, context_key=COURSE_KEY),
        ]
        course_names = {COURSE_KEY: ' Visible course '}
        organization_names = {
            'org': ' Organization One ',
            'someorg': ' Organization Two ',
        }
        with patch(REGISTRY_PATCH) as registry, \
                patch(COURSE_NAMES_PATCH, return_value=course_names) as get_names, \
                patch(ORGANIZATION_NAMES_PATCH, return_value=organization_names) as get_org_names:
            names = CreationContextPolicy(actor(is_staff=True)).context_display_names(rows)

        get_names.assert_called_once_with({COURSE_KEY, OTHER_KEY})
        get_org_names.assert_called_once_with({'org', 'someorg', 'missingorg'})
        registry.assert_not_called()
        self.assertEqual(names, {
            ('course', COURSE_KEY): ' Visible course ',
            ('organization', 'org'): ' Organization One ',
            ('organization', 'SomeOrg'): ' Organization Two ',
            ('site', ''): 'Your platform name here',
        })

    def test_site_context_names_omit_missing_and_convert_lazy_setting(self):
        cases = (
            ('   ', {('site', ''): '   '}),
            (None, {}),
            (gettext_lazy('Lazy site'), {('site', ''): 'Lazy site'}),
        )
        for platform_name, expected in cases:
            with self.subTest(platform_name=platform_name), override_settings(PLATFORM_NAME=platform_name), \
                    self.no_platform_facts():
                names = CreationContextPolicy(actor(is_staff=True)).context_display_names([
                    SimpleNamespace(context_type='site', context_key=''),
                ])
                self.assertEqual(names, expected)
                for name in names.values():
                    self.assertIsInstance(name, str)


class IneligibleActorVisibilityTests(NoPlatformFactsMixin, GlobalStaffPatchMixin, TestCase):
    """An ineligible actor lists nothing, before any platform or course-key read."""

    def make_configuration(self, name, context_type='course', context_key=COURSE_KEY):
        """Create one row directly, bypassing the mutation module."""
        return ReusableLtiConfiguration.objects.create(
            name=name,
            version=ReusableLtiConfiguration.LTI_1P1,
            context_type=context_type,
            context_key=context_key,
        )

    def make_every_context(self):
        """Create a row in every context shape an ineligible actor might reach."""
        self.make_configuration('Selected')
        self.make_configuration('Other', context_key=OTHER_KEY)
        self.make_configuration('Organization', context_type='organization', context_key='org')
        self.make_configuration('Site', context_type='site', context_key='')
        self.make_configuration('Copied', context_type=None, context_key=COURSE_KEY)

    def test_ineligible_actors_list_nothing_before_any_platform_read(self):
        self.make_every_context()
        rows = list(ReusableLtiConfiguration.objects.all())
        filters = (None, COURSE_KEY, OTHER_KEY, CCX_KEY, 'not-a-course', CourseKey.from_string(COURSE_KEY))
        for label, user in denied_actors():
            for course_key in filters:
                with self.subTest(actor=label, course_key=course_key), self.no_platform_facts():
                    queryset = CreationContextPolicy(user).visible_configurations(course_key=course_key)
                    self.assertEqual(queryset.count(), 0)
            with self.subTest(actor=label, call='context_names'), self.no_platform_facts():
                self.assertEqual(CreationContextPolicy(user).context_display_names(rows), {})
