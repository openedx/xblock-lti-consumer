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
from django.db.models.functions import Lower
from django.test import SimpleTestCase
from opaque_keys.edx.locator import CourseLocator, LibraryLocator

import lti_consumer
from lti_consumer.plugin import compat

CMS_MODULE = 'cms.djangoapps.contentstore.views.course'
AUTH_MODULE = 'common.djangoapps.student.auth'
ROLES_MODULE = 'common.djangoapps.student.roles'
AUTHZ_DECORATORS_MODULE = 'openedx.core.djangoapps.authz.decorators'
AUTHZ_PERMISSIONS_MODULE = 'openedx_authz.constants.permissions'
EDIT_COURSE_CONTENT = 'courses.edit_course_content'
COURSE_OVERVIEWS_MODULE = 'openedx.core.djangoapps.content.course_overviews.models'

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


def fake_platform(*, has_authz=True, authz_courses=(), editable=(), readable=(), legacy_admin=False):
    """Return fakes of the platform's course checks and the modules to inject for them.

    ``authz_courses`` have the AuthZ flag on and ``editable`` ones grant the AuthZ permission.
    ``readable`` and ``legacy_admin`` are the legacy answers. ``has_authz=False`` leaves out what
    releases without AuthZ course checks don't have.
    """
    # Verawood's signature, the oldest one with AuthZ: any other argument raises TypeError.
    check = Mock(side_effect=lambda user, authz_permission, course_key, legacy_permission=None: course_key in editable)
    read_access = Mock(side_effect=lambda user, course_key: course_key in readable)
    instructor_role = Mock()
    instructor_role.return_value.has_user.return_value = legacy_admin

    auth = ModuleType(AUTH_MODULE)
    auth.has_studio_read_access = read_access
    roles = ModuleType(ROLES_MODULE)
    roles.CourseInstructorRole = instructor_role
    decorators = permissions = None
    if has_authz:
        roles.enable_authz_course_authoring = lambda course_key: course_key in authz_courses
        decorators = ModuleType(AUTHZ_DECORATORS_MODULE)
        decorators.user_has_course_permission = check
        permissions = ModuleType(AUTHZ_PERMISSIONS_MODULE)
        permissions.COURSES_EDIT_COURSE_CONTENT = SimpleNamespace(identifier=EDIT_COURSE_CONTENT)

    # A None entry makes the import fail. Any other openedx-authz module is refused, because not
    # all of them exist in Verawood.
    modules = {
        AUTH_MODULE: auth,
        ROLES_MODULE: roles,
        AUTHZ_DECORATORS_MODULE: decorators,
        AUTHZ_PERMISSIONS_MODULE: permissions,
        'openedx_authz': None,
    }
    return SimpleNamespace(modules=modules, check=check, read_access=read_access, instructor_role=instructor_role)


class StudioAccessibleCourseKeysAdapterTests(SimpleTestCase):
    """The CMS catalog proposes candidates and each one is re-checked for the course permission.

    The catalog's AccessListFallback branch can list every course, so the per-course
    check is what stops one stale course-less role row from exposing every course and
    organization configuration.
    """

    def catalog(self, course_ids=(), **kwargs):
        """Return the module to inject and the fake catalog call."""
        catalog = Mock(return_value=([SimpleNamespace(id=course_id) for course_id in course_ids], []), **kwargs)
        cms = ModuleType(CMS_MODULE)
        cms.get_courses_accessible_to_user = catalog
        return {CMS_MODULE: cms}, catalog

    def test_catalog_candidates_are_rechecked_per_course(self):
        editable = CourseLocator('Org', 'Editable', 'Run')
        view_only = CourseLocator('Org', 'ViewOnly', 'Run')
        legacy = CourseLocator('Org', 'Legacy', 'Run')
        denied = CourseLocator('Org', 'Denied', 'Run')
        user = SimpleNamespace(is_authenticated=True, username='author')
        cms, candidates = self.catalog([
            editable,
            editable,
            view_only,
            legacy,
            denied,
            LibraryLocator(org='Org', library='Library'),
            CCXLocator.from_string('ccx-v1:Org+Course+Run+ccx@1'),
            'not-a-course-key',
        ])
        platform = fake_platform(
            authz_courses={editable, view_only}, editable={editable}, readable={view_only, legacy},
        )
        with patch.dict('sys.modules', {**cms, **platform.modules}):
            self.assertEqual(compat.get_studio_accessible_course_keys(SimpleNamespace(is_authenticated=False)), [])
            # Legacy read access grants nothing on a course with AuthZ on, and the refused legacy
            # course is dropped; a stale course-less role row cannot expose it.
            self.assertEqual(compat.get_studio_accessible_course_keys(user), [editable, legacy])

        candidates.assert_called_once()
        request = candidates.call_args.args[0]
        self.assertIs(request.user, user)
        # Caller-controlled GET filters are never forwarded to the catalog method.
        self.assertEqual(request.GET, {})
        # Only the deduplicated normal course keys are re-checked, once each and by one check.
        self.assertCountEqual(platform.check.call_args_list, [
            call(user, EDIT_COURSE_CONTENT, editable), call(user, EDIT_COURSE_CONTENT, view_only),
        ])
        self.assertCountEqual(platform.read_access.call_args_list, [call(user, legacy), call(user, denied)])

    def test_legacy_read_access_decides_without_platform_authz(self):
        readable = CourseLocator('Org', 'Readable', 'Run')
        denied = CourseLocator('Org', 'Denied', 'Run')
        cms, _candidates = self.catalog([readable, denied])
        platform = fake_platform(has_authz=False, readable={readable})
        with patch.dict('sys.modules', {**cms, **platform.modules}):
            self.assertEqual(
                compat.get_studio_accessible_course_keys(SimpleNamespace(is_authenticated=True)), [readable],
            )

    def test_platform_failures_surface(self):
        user = SimpleNamespace(is_authenticated=True)
        course_key = CourseLocator('Org', 'Course', 'Run')
        cms, _candidates = self.catalog(side_effect=RuntimeError('CMS unavailable'))
        with patch.dict('sys.modules', {**cms, **fake_platform().modules}):
            # Never swallowed into a denial or an allow.
            with self.assertRaisesRegex(RuntimeError, 'CMS unavailable'):
                compat.get_studio_accessible_course_keys(user)

        cms, _candidates = self.catalog([course_key])
        platform = fake_platform(authz_courses={course_key})
        platform.check.side_effect = RuntimeError('permission backend unavailable')
        with patch.dict('sys.modules', {**cms, **platform.modules}):
            with self.assertRaisesRegex(RuntimeError, 'permission backend unavailable'):
                compat.get_studio_accessible_course_keys(user)


class ManageCourseConfigurationsCompatTests(SimpleTestCase):
    """Creating and updating follow the AuthZ course flag, with the legacy Admin role as fallback."""

    course_key = CourseLocator('Org', 'Course', 'Run')

    def can_manage(self, platform):
        """Return the adapter's answer on a fake platform."""
        with patch.dict('sys.modules', platform.modules):
            return compat.user_can_manage_course_configurations('author', self.course_key)

    def test_authz_permission_decides_when_the_flag_is_on(self):
        for allowed in (True, False):
            with self.subTest(allowed=allowed):
                # A leftover legacy Admin role grants nothing on a course with AuthZ on.
                platform = fake_platform(
                    authz_courses={self.course_key}, editable={self.course_key} if allowed else (), legacy_admin=True,
                )
                self.assertIs(self.can_manage(platform), allowed)
                platform.check.assert_called_once_with('author', EDIT_COURSE_CONTENT, self.course_key)
                platform.instructor_role.assert_not_called()

    def test_legacy_admin_role_decides_when_authz_is_off_or_missing(self):
        for has_authz in (True, False):
            for legacy_admin in (True, False):
                with self.subTest(has_authz=has_authz, legacy_admin=legacy_admin):
                    # Neither an AuthZ permission nor Studio read access, which Staff have, is enough.
                    platform = fake_platform(
                        has_authz=has_authz, editable={self.course_key}, readable={self.course_key},
                        legacy_admin=legacy_admin,
                    )
                    self.assertIs(self.can_manage(platform), legacy_admin)
                    platform.check.assert_not_called()
                    platform.instructor_role.assert_called_once_with(self.course_key)
                    platform.instructor_role.return_value.has_user.assert_called_once_with('author')

    def test_missing_authz_modules_fail_closed_when_the_flag_is_on(self):
        for module in (AUTHZ_DECORATORS_MODULE, AUTHZ_PERMISSIONS_MODULE):
            with self.subTest(module=module):
                platform = fake_platform(
                    authz_courses={self.course_key}, editable={self.course_key}, legacy_admin=True,
                )
                platform.modules[module] = None
                # The flag is on, so falling back to the legacy role would bypass AuthZ: the import must fail instead.
                with self.assertRaises(ImportError):
                    self.can_manage(platform)
                platform.check.assert_not_called()
                platform.instructor_role.assert_not_called()


class CatalogMetadataAdapterTests(SimpleTestCase):
    """Catalog metadata adapters batch course/org display names and lazy org keys."""

    def test_course_display_names_batch_fallbacks_and_empty_inputs(self):
        first = CourseLocator('Org', 'Course', 'Run')
        second = CourseLocator('Org', 'Other', 'Run')
        whitespace_display = CourseLocator('Org', 'WhitespaceDisplay', 'Run')
        no_display = CourseLocator('Org', 'NoDisplay', 'Run')
        keys = {str(first), 'not-a-course-key', str(second), str(whitespace_display), str(no_display)}
        model = Mock(name='CourseOverview')
        module = ModuleType(COURSE_OVERVIEWS_MODULE)
        module.CourseOverview = model
        with patch.dict('sys.modules', {COURSE_OVERVIEWS_MODULE: module}):
            self.assertEqual(compat.get_course_display_names(set()), {})
            self.assertEqual(compat.get_course_display_names([]), {})
            self.assertEqual(compat.get_course_display_names(['not-a-course-key', 'bad-key']), {})
            model.get_all_courses.assert_not_called()
            model.get_all_courses.return_value = [
                SimpleNamespace(id=first, display_name='  Active course  '),
                SimpleNamespace(id=second, display_name=None, display_name_with_default=' Fallback course '),
                SimpleNamespace(
                    id=whitespace_display, display_name='   ', display_name_with_default=' Platform default ',
                ),
                SimpleNamespace(id=no_display, display_name=None, display_name_with_default='   '),
            ]
            names = compat.get_course_display_names(keys)

        model.get_all_courses.assert_called_once_with(
            course_keys={first, second, whitespace_display, no_display},
        )
        self.assertEqual(names, {
            str(first): '  Active course  ',
            str(second): ' Fallback course ',
            str(whitespace_display): ' Platform default ',
            str(no_display): str(no_display),
        })

    def test_organization_display_names_batches_active_and_skips_blank_or_ambiguous_rows(self):
        self.assertEqual(compat.get_organization_display_names(set()), {})
        self.assertEqual(compat.get_organization_display_names(['', '   ', None]), {})
        model = Mock(name='Organization')
        queryset = Mock(name='OrganizationQueryset')
        model.objects.filter.return_value = queryset
        queryset.annotate.return_value = queryset
        queryset.filter.return_value = queryset
        queryset.values_list.return_value = [
            ('mixedcase', ' Untrimmed Name '),
            ('upperkey', ' Upper Name '),
            ('blank', '   '),
            ('missing', None),
            ('invalid', 42),
            ('ambiguous', 'First'),
            ('ambiguous', 'Second'),
            ('latevalid', '   '),
            ('latevalid', 'Second valid'),
        ]
        package = ModuleType('organizations')
        package.__path__ = []
        models_module = ModuleType('organizations.models')
        models_module.Organization = model
        with patch.dict('sys.modules', {'organizations': package, 'organizations.models': models_module}):
            names = compat.get_organization_display_names({
                'MixedCase', 'UpperKey', 'blank', 'missing', 'invalid',
                'ambiguous', 'latevalid', ' ',
            })

        model.objects.filter.assert_called_once_with(active=True)
        queryset.annotate.assert_called_once()
        self.assertIsInstance(
            queryset.annotate.call_args.kwargs['normalized_short_name'],
            Lower,
        )
        queryset.filter.assert_called_once_with(normalized_short_name__in={
            'mixedcase', 'upperkey', 'blank', 'missing', 'invalid', 'ambiguous', 'latevalid',
        })
        queryset.values_list.assert_called_once_with('normalized_short_name', 'name')
        self.assertEqual(names, {
            'mixedcase': ' Untrimmed Name ',
            'upperkey': ' Upper Name ',
        })

    def test_org_course_keys_uses_platform_org_filter_with_lazy_flat_queryset(self):
        model = Mock(name='CourseOverview')
        lazy_keys = Mock(name='LazyCourseKeyQueryset')
        model.get_all_courses.return_value.order_by.return_value.values_list.return_value = lazy_keys
        module = ModuleType(COURSE_OVERVIEWS_MODULE)
        module.CourseOverview = model
        with patch.dict('sys.modules', {COURSE_OVERVIEWS_MODULE: module}):
            keys = compat.get_course_keys_for_org('Org')

        model.get_all_courses.assert_called_once_with(orgs=['Org'])
        model.get_all_courses.return_value.order_by.assert_called_once_with()
        model.get_all_courses.return_value.order_by.return_value.values_list.assert_called_once_with(
            'id', flat=True,
        )
        self.assertIs(keys, lazy_keys)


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
