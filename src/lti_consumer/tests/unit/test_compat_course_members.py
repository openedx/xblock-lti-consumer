"""
Tests for the ``get_course_members`` compatibility layer.

The LMS modules are absent here, so fakes are injected into sys.modules. The fake LMS
``get_course_members`` reads ``user.profile.name`` like the real one, so a member
without a profile raises the same kind of error the LMS raises.
"""
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from django.core.exceptions import ObjectDoesNotExist
from django.test import SimpleTestCase, override_settings
from opaque_keys.edx.locator import CourseLocator

from lti_consumer.exceptions import LtiError
from lti_consumer.plugin import compat

MODELS_MODULE = 'common.djangoapps.student.models'
COURSE_API_MODULE = 'lms.djangoapps.course_api.api'
COURSE_API_EXCEPTIONS_MODULE = 'lms.djangoapps.course_api.exceptions'

COURSE_KEY = CourseLocator('Org', 'Course', 'Run')


class UserProfileDoesNotExist(ObjectDoesNotExist):
    """Stands in for ``UserProfile.DoesNotExist``."""


class MissingProfile(UserProfileDoesNotExist, AttributeError):
    """
    Stands in for ``User.profile.RelatedObjectDoesNotExist``.

    Django builds that class from the related model's ``DoesNotExist`` and ``AttributeError``.
    """


class OverEnrollmentLimitException(Exception):
    """Stands in for the LMS ``OverEnrollmentLimitException``."""


class FakeQuerySet(list):
    """A list that slices into another FakeQuerySet and answers ``exists()``."""

    def __getitem__(self, item):
        result = super().__getitem__(item)
        return FakeQuerySet(result) if isinstance(item, slice) else result

    def exists(self):
        return bool(self)


class FakeUser:
    """A user whose ``profile`` raises like Django's reverse one-to-one when there is no row."""

    def __init__(self, user_id, name=None):
        self.id = user_id
        self.username = f'user_{user_id}'
        self.email = f'user{user_id}@example.com'
        self._name = name

    @property
    def profile(self):
        if self._name is None:
            raise MissingProfile('User has no profile.')
        return SimpleNamespace(name=self._name)


def enrollment(user, mode):
    return SimpleNamespace(user_id=user.id, user=user, mode=mode)


def access_role(user, role):
    return SimpleNamespace(user_id=user.id, user=user, role=role)


def lms_get_course_members(enrollments, access_roles):
    """
    Build a fake of the LMS ``get_course_members`` that reads every member's profile name.
    """
    def _get_course_members(course_key):  # pylint: disable=unused-argument
        members = {}
        for item in list(enrollments) + list(access_roles):
            members.setdefault(item.user_id, {'id': item.user_id, 'name': item.user.profile.name})
        return members

    return _get_course_members


def lms_modules(get_course_members, enrollments=(), access_roles=()):
    """
    Return the fake LMS modules ``compat.get_course_members`` imports, and their mocks.
    """
    mocks = SimpleNamespace(
        get_course_members=Mock(side_effect=get_course_members),
        CourseEnrollment=Mock(),
        CourseAccessRole=Mock(),
    )
    mocks.CourseEnrollment.get_active_enrollments_in_course.side_effect = lambda _key: FakeQuerySet(enrollments)
    mocks.CourseAccessRole.access_roles_in_course.side_effect = lambda _key: FakeQuerySet(access_roles)

    models = ModuleType(MODELS_MODULE)
    models.UserProfile = SimpleNamespace(DoesNotExist=UserProfileDoesNotExist)
    models.CourseEnrollment = mocks.CourseEnrollment
    models.CourseAccessRole = mocks.CourseAccessRole

    course_api = ModuleType(COURSE_API_MODULE)
    course_api.get_course_members = mocks.get_course_members

    exceptions = ModuleType(COURSE_API_EXCEPTIONS_MODULE)
    exceptions.OverEnrollmentLimitException = OverEnrollmentLimitException

    modules = {
        MODELS_MODULE: models,
        COURSE_API_MODULE: course_api,
        COURSE_API_EXCEPTIONS_MODULE: exceptions,
    }
    return modules, mocks


def members_with_missing_profiles():
    """
    Return enrollments and access roles mixing users with and without profiles.

    - user 1: enrolled and staff, has a profile
    - user 2: enrolled, no profile
    - user 3: instructor only, no profile
    - user 4: staff and instructor only, has a profile
    """
    alice, bob, carol, dave = FakeUser(1, 'Alice'), FakeUser(2), FakeUser(3), FakeUser(4, 'Dave')
    enrollments = [enrollment(alice, 'verified'), enrollment(bob, 'audit')]
    access_roles = [
        access_role(alice, 'staff'),
        access_role(carol, 'instructor'),
        access_role(dave, 'staff'),
        access_role(dave, 'instructor'),
    ]
    return enrollments, access_roles


@override_settings(COURSE_MEMBER_API_ENROLLMENT_LIMIT=10)
class GetCourseMembersTests(SimpleTestCase):
    """
    ``compat.get_course_members`` tolerates members without a user profile.
    """

    def test_returns_the_lms_result_unchanged(self):
        result = {1: {'id': 1, 'name': 'Alice', 'roles': ['student']}}
        modules, mocks = lms_modules(Mock(return_value=result))
        with patch.dict('sys.modules', modules):
            self.assertIs(compat.get_course_members(COURSE_KEY), result)

        mocks.get_course_members.assert_called_once_with(COURSE_KEY)
        mocks.CourseEnrollment.get_active_enrollments_in_course.assert_not_called()
        mocks.CourseAccessRole.access_roles_in_course.assert_not_called()

    def test_members_without_profile_get_an_empty_name(self):
        enrollments, access_roles = members_with_missing_profiles()
        modules, mocks = lms_modules(lms_get_course_members(enrollments, access_roles), enrollments, access_roles)

        with patch.dict('sys.modules', modules), patch.object(compat.log, 'warning') as warning:
            members = compat.get_course_members(COURSE_KEY)

        self.assertEqual(members, {
            1: {
                'id': 1,
                'username': 'user_1',
                'email': 'user1@example.com',
                'name': 'Alice',
                'enrollment_mode': 'verified',
                'roles': ['student', 'staff'],
            },
            2: {
                'id': 2,
                'username': 'user_2',
                'email': 'user2@example.com',
                'name': '',
                'enrollment_mode': 'audit',
                'roles': ['student'],
            },
            3: {
                'id': 3,
                'username': 'user_3',
                'email': 'user3@example.com',
                'name': '',
                'enrollment_mode': None,
                'roles': ['instructor'],
            },
            4: {
                'id': 4,
                'username': 'user_4',
                'email': 'user4@example.com',
                'name': 'Dave',
                'enrollment_mode': None,
                'roles': ['staff', 'instructor'],
            },
        })
        warning.assert_called_once()
        mocks.CourseEnrollment.get_active_enrollments_in_course.assert_called_with(COURSE_KEY)
        mocks.CourseAccessRole.access_roles_in_course.assert_called_once_with(COURSE_KEY)

    def test_role_only_member_without_profile_gets_an_empty_name(self):
        alice, bob, carol = FakeUser(1, 'Alice'), FakeUser(2, 'Bob'), FakeUser(3)
        enrollments = [enrollment(alice, 'verified'), enrollment(bob, 'audit')]
        access_roles = [access_role(carol, 'instructor')]
        modules, mocks = lms_modules(lms_get_course_members(enrollments, access_roles), enrollments, access_roles)

        with patch.dict('sys.modules', modules), patch.object(compat.log, 'warning') as warning:
            members = compat.get_course_members(COURSE_KEY)

        self.assertEqual(members, {
            1: {
                'id': 1,
                'username': 'user_1',
                'email': 'user1@example.com',
                'name': 'Alice',
                'enrollment_mode': 'verified',
                'roles': ['student'],
            },
            2: {
                'id': 2,
                'username': 'user_2',
                'email': 'user2@example.com',
                'name': 'Bob',
                'enrollment_mode': 'audit',
                'roles': ['student'],
            },
            3: {
                'id': 3,
                'username': 'user_3',
                'email': 'user3@example.com',
                'name': '',
                'enrollment_mode': None,
                'roles': ['instructor'],
            },
        })
        warning.assert_called_once()
        mocks.CourseAccessRole.access_roles_in_course.assert_called_once_with(COURSE_KEY)

    def test_over_enrollment_limit_raises_lti_error(self):
        modules, _mocks = lms_modules(OverEnrollmentLimitException('too many'))
        with patch.dict('sys.modules', modules):
            with self.assertRaisesRegex(LtiError, 'NRPS is not available'):
                compat.get_course_members(COURSE_KEY)

    @override_settings(COURSE_MEMBER_API_ENROLLMENT_LIMIT=1)
    def test_fallback_keeps_the_enrollment_limit(self):
        enrollments, access_roles = members_with_missing_profiles()
        modules, mocks = lms_modules(MissingProfile('User has no profile.'), enrollments, access_roles)
        with patch.dict('sys.modules', modules):
            with self.assertRaisesRegex(LtiError, 'NRPS is not available'):
                compat.get_course_members(COURSE_KEY)

        mocks.CourseAccessRole.access_roles_in_course.assert_not_called()

    @override_settings(COURSE_MEMBER_API_ENROLLMENT_LIMIT=2)
    def test_fallback_allows_enrollments_equal_to_the_limit(self):
        enrollments, access_roles = members_with_missing_profiles()
        modules, mocks = lms_modules(MissingProfile('User has no profile.'), enrollments, access_roles)
        with patch.dict('sys.modules', modules):
            members = compat.get_course_members(COURSE_KEY)

        self.assertEqual(sorted(members), [1, 2, 3, 4])
        self.assertEqual(members[2]['name'], '')
        self.assertEqual(members[2]['roles'], ['student'])
        self.assertEqual(members[3]['name'], '')
        self.assertEqual(members[3]['roles'], ['instructor'])
        self.assertEqual(members[4]['name'], 'Dave')
        self.assertEqual(members[4]['roles'], ['staff', 'instructor'])
        mocks.CourseAccessRole.access_roles_in_course.assert_called_once_with(COURSE_KEY)

    def test_unrelated_does_not_exist_is_reraised(self):
        class CourseOverviewDoesNotExist(ObjectDoesNotExist):
            pass

        modules, mocks = lms_modules(CourseOverviewDoesNotExist('missing course'))
        with patch.dict('sys.modules', modules):
            with self.assertRaises(CourseOverviewDoesNotExist):
                compat.get_course_members(COURSE_KEY)

        mocks.CourseEnrollment.get_active_enrollments_in_course.assert_not_called()
        mocks.CourseAccessRole.access_roles_in_course.assert_not_called()
