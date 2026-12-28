"""Tests for the reusable-configuration Studio catalog compatibility layer.

Each adapter is exercised as a thin seam over a package that is absent here, so the
externally owned modules are injected into sys.modules and nothing in this package is
faked. The adapter also imports on its own in a fresh interpreter with every platform
package refused, so no Django app registry can preload it for the check.
"""
import json
import os
import subprocess
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, call, patch

from ccx_keys.locator import CCXLocator
from django.test import SimpleTestCase
from opaque_keys.edx.locator import CourseLocator, LibraryLocator

import lti_consumer
from lti_consumer.plugin import compat

CMS_MODULE = 'cms.djangoapps.contentstore.views.course'
ROLES_MODULE = 'common.djangoapps.student.roles'
AUTHZ_DECORATORS_MODULE = 'openedx.core.djangoapps.authz.decorators'
AUTHZ_CONSTANTS_MODULE = 'openedx.core.djangoapps.authz.constants'
AUTHZ_PERMISSIONS_MODULE = 'openedx_authz.authz'
EDIT_COURSE_CONTENT = 'courses.edit_course_content'

SOURCE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(lti_consumer.__file__)))

#: The platform package roots the adapter must never import, a swallowed ImportError included.
PLATFORM_ROOTS = ('cms', 'lms', 'openedx', 'common')

PLATFORM_IMPORT_RECORDER = '''
import sys

ATTEMPTS = []


class _RecordingPlatformImports:
    """Refuse the platform packages, recording every attempt, a swallowed one included."""

    blocked = {blocked}

    def find_spec(self, name, path=None, target=None):
        if name.split('.')[0] in self.blocked:
            ATTEMPTS.append(name)
            raise ImportError(f'{name} is not available on a standalone install')
        return None


sys.meta_path.insert(0, _RecordingPlatformImports())
'''.replace('{blocked}', repr(PLATFORM_ROOTS))

LAZY_IMPORT_SCRIPT = PLATFORM_IMPORT_RECORDER + '''
import json

# Stage 1: the adapter imports on a bare interpreter, before any app registry exists.
import lti_consumer.plugin.compat as compat

compat_report = {
    'attempts': list(ATTEMPTS),
    'path': compat.__file__,
    'modules': [
        compat.get_studio_accessible_course_keys.__module__,
        compat.user_is_global_staff.__module__,
    ],
}
del ATTEMPTS[:]

# Stage 2: the same interpreter then loads the policy and mutation modules through a real registry.
from django.conf import settings

settings.configure(
    INSTALLED_APPS=['django.contrib.contenttypes', 'django.contrib.auth', 'lti_consumer'],
    DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}},
    USE_TZ=True,
)

import django

django.setup()

# Only the import of the modules under test counts: the app registry may load its own seams.
del ATTEMPTS[:]

import lti_consumer.reusable
import lti_consumer.reusable_context

print(json.dumps({
    'compat': compat_report,
    'attempts': list(ATTEMPTS),
    'paths': [lti_consumer.reusable.__file__, lti_consumer.reusable_context.__file__],
}))
'''

RECORDER_SELF_CHECK_SCRIPT = PLATFORM_IMPORT_RECORDER + '''
import json

# A swallowed ImportError still leaves its attempt behind, so this proves the recorder sees it.
for root in _RecordingPlatformImports.blocked:
    try:
        __import__(f'{root}.djangoapps.probe')
    except ImportError:
        pass

print(json.dumps(ATTEMPTS))
'''


def authz_modules(check):
    """Return the AuthZ modules to inject, with ``check`` as ``user_has_course_permission``."""
    decorators = ModuleType(AUTHZ_DECORATORS_MODULE)
    decorators.user_has_course_permission = check
    constants = ModuleType(AUTHZ_CONSTANTS_MODULE)
    constants.LegacyAuthoringPermission = SimpleNamespace(READ='read', WRITE='write')
    permissions = ModuleType(AUTHZ_PERMISSIONS_MODULE)
    permissions.COURSES_EDIT_COURSE_CONTENT = SimpleNamespace(identifier=EDIT_COURSE_CONTENT)
    return {
        AUTHZ_DECORATORS_MODULE: decorators,
        AUTHZ_CONSTANTS_MODULE: constants,
        AUTHZ_PERMISSIONS_MODULE: permissions,
    }


class StudioAccessibleCourseKeysAdapterTests(SimpleTestCase):
    """The CMS catalog proposes candidates and each one is re-checked for the course permission.

    The catalog's AccessListFallback branch can list every course, so the per-course
    check is what stops one stale course-less role row from exposing every course and
    organization configuration.
    """

    def seams(self, candidates=None, readable=(), **kwargs):
        """Return the modules to inject, the fake catalog call and the fake permission check."""
        catalog = Mock(return_value=(candidates or [], []), **kwargs)
        cms = ModuleType(CMS_MODULE)
        cms.get_courses_accessible_to_user = catalog
        check = Mock(side_effect=lambda _user, _permission, course_key, **_fallback: course_key in readable)
        return {CMS_MODULE: cms, **authz_modules(check)}, catalog, check

    def test_catalog_candidates_are_rechecked_per_course(self):
        first = CourseLocator('Org', 'Course', 'Run')
        second = CourseLocator('Org', 'Other', 'Run')
        denied = CourseLocator('Org', 'Denied', 'Run')
        user = SimpleNamespace(is_authenticated=True, username='author')
        modules, candidates, check = self.seams([
            SimpleNamespace(id=first),
            SimpleNamespace(id=first),
            SimpleNamespace(id=second),
            SimpleNamespace(id=denied),
            SimpleNamespace(id=LibraryLocator(org='Org', library='Library')),
            SimpleNamespace(id=CCXLocator.from_string('ccx-v1:Org+Course+Run+ccx@1')),
            SimpleNamespace(id='not-a-course-key'),
        ], readable={first, second})
        with patch.dict('sys.modules', modules):
            self.assertEqual(compat.get_studio_accessible_course_keys(SimpleNamespace(is_authenticated=False)), [])
            # The refused course is dropped; a stale course-less role row cannot expose it.
            self.assertEqual(compat.get_studio_accessible_course_keys(user), [first, second])

        candidates.assert_called_once()
        request = candidates.call_args.args[0]
        self.assertIs(request.user, user)
        # Caller-controlled GET filters are never forwarded to the catalog method.
        self.assertEqual(request.GET, {})
        # Only the deduplicated normal course keys are re-checked, once each. Legacy Studio
        # read access applies when AuthZ is off, so legacy Staff keep read-only access.
        self.assertCountEqual(check.call_args_list, [
            call(user, EDIT_COURSE_CONTENT, course_key, legacy_permission='read')
            for course_key in (first, second, denied)
        ])

    def test_platform_failures_surface(self):
        user = SimpleNamespace(is_authenticated=True)
        cms, _candidates, _check = self.seams(side_effect=RuntimeError('CMS unavailable'))
        with patch.dict('sys.modules', cms):
            # Never swallowed into a denial or an allow.
            with self.assertRaisesRegex(RuntimeError, 'CMS unavailable'):
                compat.get_studio_accessible_course_keys(user)

        modules, _candidates, check = self.seams([SimpleNamespace(id=CourseLocator('Org', 'Course', 'Run'))])
        check.side_effect = RuntimeError('permission backend unavailable')
        with patch.dict('sys.modules', modules):
            with self.assertRaisesRegex(RuntimeError, 'permission backend unavailable'):
                compat.get_studio_accessible_course_keys(user)


class ManageCourseConfigurationsCompatTests(SimpleTestCase):
    """Creating and updating follow the AuthZ course flag, with the legacy Admin role as fallback."""

    def can_manage(self, authz_enabled, authz_allowed=False, legacy_admin=False):
        """Return the adapter's answer over fakes that follow the platform's flag semantics."""
        user = object()
        course_key = CourseLocator('Org', 'Course', 'Run')
        check = Mock(side_effect=lambda _user, _permission, _key, legacy_permission=None, default_fallback=False: (
            authz_allowed if authz_enabled else default_fallback
        ))
        instructor_role = Mock()
        instructor_role.return_value.has_user.return_value = legacy_admin
        roles = ModuleType(ROLES_MODULE)
        roles.CourseInstructorRole = instructor_role
        with patch.dict('sys.modules', {ROLES_MODULE: roles, **authz_modules(check)}):
            result = compat.user_can_manage_course_configurations(user, course_key)
        # No legacy READ or WRITE permission is passed: both would let legacy Staff in.
        check.assert_called_once_with(user, EDIT_COURSE_CONTENT, course_key, default_fallback=legacy_admin)
        instructor_role.assert_called_once_with(course_key)
        instructor_role.return_value.has_user.assert_called_once_with(user)
        return result

    def test_authz_permission_decides_when_the_flag_is_on(self):
        self.assertTrue(self.can_manage(authz_enabled=True, authz_allowed=True))
        self.assertFalse(self.can_manage(authz_enabled=True, authz_allowed=False))
        # A leftover legacy Admin role grants nothing on a course with AuthZ on.
        self.assertFalse(self.can_manage(authz_enabled=True, authz_allowed=False, legacy_admin=True))

    def test_legacy_admin_role_decides_when_the_flag_is_off(self):
        self.assertTrue(self.can_manage(authz_enabled=False, legacy_admin=True))
        self.assertFalse(self.can_manage(authz_enabled=False, legacy_admin=False))
        # An AuthZ permission grants nothing on a course with AuthZ off.
        self.assertFalse(self.can_manage(authz_enabled=False, authz_allowed=True))


class GlobalStaffCompatTests(SimpleTestCase):
    """The Global Staff seam delegates to the canonical platform role class."""

    def test_delegates_to_the_platform_role_and_keeps_superuser_access(self):
        user = object()
        result = object()
        role = Mock()
        role.has_user.return_value = result
        global_staff = Mock(return_value=role)
        roles = ModuleType(ROLES_MODULE)
        roles.GlobalStaff = global_staff
        with patch.dict('sys.modules', {ROLES_MODULE: roles}):
            self.assertIs(compat.user_is_global_staff(user), result)
        global_staff.assert_called_once_with()
        role.has_user.assert_called_once_with(user)

        # A superuser bypasses the platform role lookup and keeps access.
        superuser = SimpleNamespace(is_superuser=True, is_staff=False)
        role = Mock()
        role.has_user.return_value = False
        roles = ModuleType(ROLES_MODULE)
        roles.GlobalStaff = Mock(return_value=role)
        with patch.dict('sys.modules', {ROLES_MODULE: roles}):
            self.assertTrue(compat.user_is_global_staff(superuser))
        role.has_user.assert_not_called()


class OtherPlatformAdaptersTests(SimpleTestCase):
    """The remaining reusable-configuration adapters stay thin platform seams."""

    def test_remaining_seams_delegate_to_canonical_platform_apis(self):
        organizations = ModuleType('organizations.api')
        organizations.get_organizations = Mock(return_value=['org'])
        with patch.dict('sys.modules', {'organizations.api': organizations}):
            self.assertEqual(compat.get_active_organizations(), ['org'])
        organizations.get_organizations.assert_called_once_with()


class LazyPlatformImportTests(SimpleTestCase):
    """The app modules import on a standalone install, with no platform package installed."""

    def run_script(self, script):
        """Run one script in a fresh interpreter that prefers the source checkout over an installed copy."""
        environment = dict(os.environ)
        environment['PYTHONPATH'] = os.pathsep.join(
            [SOURCE_ROOT] + [part for part in os.environ.get('PYTHONPATH', '').split(os.pathsep) if part]
        )
        return subprocess.run(
            [sys.executable, '-c', script],
            capture_output=True,
            text=True,
            env=environment,
            check=False,
            timeout=120,
        )

    def test_modules_import_without_cms_lms_openedx_or_common(self):
        """Self-check first: the lazy-import assertion cannot pass vacuously."""
        recorder = self.run_script(RECORDER_SELF_CHECK_SCRIPT)
        self.assertEqual(recorder.returncode, 0, recorder.stderr)
        self.assertEqual(json.loads(recorder.stdout), list(PLATFORM_ROOTS))

        completed = self.run_script(LAZY_IMPORT_SCRIPT)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        report = json.loads(completed.stdout)
        self.assertEqual(report['attempts'], [])
        # The adapter imported before any app registry existed, not a shadow installed copy.
        self.assertEqual(report['compat']['attempts'], [])
        self.assertTrue(report['compat']['path'].startswith(SOURCE_ROOT + os.sep), report['compat']['path'])
        self.assertEqual(
            report['compat']['modules'], ['lti_consumer.plugin.compat', 'lti_consumer.plugin.compat'],
        )
        # The policy and mutation modules then import through a real app registry.
        self.assertEqual(len(report['paths']), 2)
        for path in report['paths']:
            self.assertTrue(path.startswith(SOURCE_ROOT + os.sep), path)
