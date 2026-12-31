"""
Compatibility layer to isolate core-platform method calls from implementation.
"""
import logging
from typing import Callable

from django.conf import settings
from django.core.exceptions import ValidationError
from django.forms import ModelForm
from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import CourseKey, UsageKey

from lti_consumer.exceptions import LtiError

log = logging.getLogger(__name__)


# Waffle flags configuration

# Namespace
WAFFLE_NAMESPACE = 'lti_consumer'

# Course Waffle Flags
# .. toggle_name: lti_consumer.enable_external_config_filter
# .. toggle_implementation: CourseWaffleFlag
# .. toggle_default: False
# .. toggle_description: Enables fetching of LTI configurations from external
#    sources like plugins using openedx-filters mechanism.
# .. toggle_use_cases: open_edx
# .. toggle_creation_date: 2022-03-31
# .. toggle_tickets: https://github.com/openedx/xblock-lti-consumer/pull/239
# .. toggle_warning: None.
ENABLE_EXTERNAL_CONFIG_FILTER = 'enable_external_config_filter'

# .. toggle_name: lti_consumer.enable_external_user_id_1p1_launches
# .. toggle_implementation: CourseWaffleFlag
# .. toggle_default: False
# .. toggle_description: Enables sending a user's external user ID, as created and stored by the external_user_ids
#    Djangoapp, instead of an anonymous user ID in LTI 1.1 launches.
# .. toggle_use_cases: open_edx
# .. toggle_creation_date: 2022-11-18
# .. toggle_tickets: https://github.com/openedx/xblock-lti-consumer/pull/307
# .. toggle_warning: None.
ENABLE_EXTERNAL_USER_ID_1P1_LAUNCHES = 'enable_external_user_id_1p1_launches'

# Waffle Flags
# .. toggle_name: lti_consumer.enable_database_config
# .. toggle_implementation: CourseWaffleFlag
# .. toggle_default: False
# .. toggle_description: Enables storing and fetching LTI configuration from the database. This should only be enabled
#                        staff members. We do not want to expose the difference between "CONFIG_ON_DB" and
#                        CONFIG_ON_XBLOCK to non-staff Studio users. This flag is provided to allow staff Studio users
#                        to test and setup LTI configurations stored in the database.
# .. toggle_use_cases: open_edx
# .. toggle_creation_date: 2022-06-29
# .. toggle_warning: None.
ENABLE_DATABASE_CONFIG = 'enable_database_config'

# .. toggle_name: lti_consumer.enable_external_multiple_launch_urls
# .. toggle_implementation: CourseWaffleFlag
# .. toggle_default: False
# .. toggle_description: Enables support for multiple external launch URLs in LTI configurations.
# .. toggle_use_cases: open_edx
# .. toggle_creation_date: 2025-04-04
# .. toggle_tickets: None
# .. toggle_warning: None.
ENABLE_EXTERNAL_MULTIPLE_LAUNCH_URLS = 'enable_external_multiple_launch_urls'


def get_external_config_waffle_flag():
    """
    Import and return Waffle flag for enabling external LTI configuration.
    """
    # pylint: disable=import-error,import-outside-toplevel
    from openedx.core.djangoapps.waffle_utils import CourseWaffleFlag
    return CourseWaffleFlag(f'{WAFFLE_NAMESPACE}.{ENABLE_EXTERNAL_CONFIG_FILTER}', __name__)


def get_external_user_id_1p1_launches_waffle_flag():
    """
    Import and return Waffle flag for enabling sending external user IDs in LTI 1.1 launches.
    """
    # pylint: disable=import-error,import-outside-toplevel
    from openedx.core.djangoapps.waffle_utils import CourseWaffleFlag
    return CourseWaffleFlag(f'{WAFFLE_NAMESPACE}.{ENABLE_EXTERNAL_USER_ID_1P1_LAUNCHES}', __name__)


def get_database_config_waffle_flag():
    # pylint: disable=import-error,import-outside-toplevel
    from openedx.core.djangoapps.waffle_utils import CourseWaffleFlag
    return CourseWaffleFlag(f'{WAFFLE_NAMESPACE}.{ENABLE_DATABASE_CONFIG}', __name__)


def get_external_multiple_launch_urls_waffle_flag():  # pragma: nocover
    """
    Import and return Waffle flag for enabling multiple launch URLs with the external LTI configurations.
    """
    # pylint: disable=import-error,import-outside-toplevel
    from openedx.core.djangoapps.waffle_utils import CourseWaffleFlag
    return CourseWaffleFlag(f'{WAFFLE_NAMESPACE}.{ENABLE_EXTERNAL_MULTIPLE_LAUNCH_URLS}', __name__)


def load_enough_xblock(location: UsageKey):  # pragma: nocover
    """
    Load enough of an xblock to read from for LTI values stored on the block.
    The block may or may not be bound to the user for actual use depending on
    what has happened in the request so far.
    """
    # pylint: disable=import-error,import-outside-toplevel
    from openedx.core.djangoapps.xblock import api as xblock_api
    from xmodule.modulestore.django import modulestore

    # Retrieve course block from modulestore
    if isinstance(location.context_key, CourseKey):
        return modulestore().get_item(location)
    # Retrieve library block from the XBlock API
    else:
        return xblock_api.load_block(location, None)


def save_xblock(block):  # pragma: nocover
    """
    Save xblock in modulestore or contentstore.
    """
    # pylint: disable=import-error,import-outside-toplevel
    from openedx.core.djangoapps.xblock import api as xblock_api
    from xmodule.modulestore.django import modulestore

    # Save course block using modulestore
    if isinstance(block.scope_ids.usage_id.context_key, CourseKey):
        return modulestore().update_item(block, None)
    # Save library block using the XBlock API
    else:
        runtime = xblock_api.get_runtime(None)
        return runtime.save_block(block)


def load_block_as_user(location):  # pragma: nocover
    """
    Load a block as the current user, or load as the anonymous user if no user is available.
    """
    # pylint: disable=import-error,import-outside-toplevel
    from crum import get_current_user, get_current_request
    from lms.djangoapps.courseware.block_render import get_block_for_descriptor

    # Retrieve block from modulestore
    block = load_enough_xblock(location)
    user = get_current_user()
    request = get_current_request()
    if user and request:
        # If we're in request scope, the block may already be bound to a user
        # and we don't need to do any more loading
        if block.scope_ids.user_id is not None and user.id == block.scope_ids.user_id:
            return block

        # If not load this block to bind it onto the user
        get_block_for_descriptor(
            user=user,
            block=block,
            student_data=None,
            course_key=location.course_key,
            track_function=None,
            request=request,
            field_data_cache=None,
        )
        return block
    else:
        return _load_block_as_anonymous_user(location, block)


def _load_block_as_anonymous_user(location, block):  # pragma: nocover
    """
    Load a block as the anonymous user because no user is available.

    This uses a few internal courseware methods to retrieve the block
    and bind an AnonymousUser to it, in a similar fashion as a `noauth` XBlock
    handler.
    """
    # pylint: disable=import-error,import-outside-toplevel
    from crum import impersonate
    from django.contrib.auth.models import AnonymousUser
    from lms.djangoapps.courseware.block_render import get_block_for_descriptor

    # ensure `crum.get_current_user` returns AnonymousUser. It returns None when outside
    # of request scope which causes error during block loading.
    user = AnonymousUser()
    with impersonate(user):
        # Load block, attaching it to AnonymousUser
        get_block_for_descriptor(
            user=user,
            block=block,
            student_data=None,
            course_key=location.course_key,
            track_function=None,
            request_token="",
            request=None,
            field_data_cache=None,
        )

        return block


def get_user_from_external_user_id(external_user_id):  # pragma: nocover
    """
    Import ExternalId model and find user by external_user_id
    """
    # pylint: disable=import-error,import-outside-toplevel
    from openedx.core.djangoapps.external_user_ids.models import ExternalId
    try:
        external_id = ExternalId.objects.get(
            external_user_id=external_user_id,
            external_id_type__name='lti'
        )
        return external_id.user
    except ExternalId.DoesNotExist as exception:
        raise LtiError('Invalid User') from exception
    except ValidationError as exception:
        raise LtiError('Invalid userID') from exception


def publish_grade(block, user, score, possible,
                  only_if_higher=False, score_deleted=None, comment=None):  # pragma: nocover
    """
    Import grades signals and publishes score by triggering SCORE_PUBLISHED signal.
    """
    # pylint: disable=import-error,import-outside-toplevel
    from lms.djangoapps.grades.api import signals as grades_signals

    # publish score
    grades_signals.SCORE_PUBLISHED.send(
        sender=None,
        block=block,
        user=user,
        raw_earned=score,
        raw_possible=possible,
        only_if_higher=only_if_higher,
        score_deleted=score_deleted,
        grader_response=comment,
    )


def user_has_access(*args, **kwargs):  # pragma: nocover
    """
    Import and run `has_access` from LMS
    """
    # pylint: disable=import-error,import-outside-toplevel
    from lms.djangoapps.courseware.access import has_access
    return has_access(*args, **kwargs)


def user_has_studio_write_access(*args, **kwargs):  # pragma: nocover
    """
    Import and run `has_studio_write_access` from common modules.

    Used to check if someone saving deep linking content has the
    correct write permissions for a given.
    """
    # pylint: disable=import-error,import-outside-toplevel
    from common.djangoapps.student.auth import has_studio_write_access
    return has_studio_write_access(*args, **kwargs)


def get_active_organizations():
    """Return active organizations through the supported organizations API."""
    # pylint: disable=import-error,import-outside-toplevel
    from organizations.api import get_organizations
    return get_organizations()


def _user_can_edit_course_content(user, course_key, legacy_check):
    """
    Check ``courses.edit_course_content`` on a course, following its AuthZ course flag.

    ``legacy_check(user, course_key)`` decides instead when ``authz.enable_course_authoring``
    is off for the course, or when the platform has no AuthZ course checks (Ulmo and older).

    The flag is checked here because Verawood's ``user_has_course_permission`` has no
    ``default_fallback``.
    """
    # pylint: disable=import-error,import-outside-toplevel
    try:
        from common.djangoapps.student.roles import enable_authz_course_authoring
    except ImportError:
        return legacy_check(user, course_key)

    if not enable_authz_course_authoring(course_key):
        return legacy_check(user, course_key)

    # Imported outside the ``try``: with the flag on, a missing module must fail, not skip AuthZ.
    from openedx.core.djangoapps.authz.decorators import user_has_course_permission
    from openedx_authz.constants.permissions import COURSES_EDIT_COURSE_CONTENT
    return user_has_course_permission(user, COURSES_EDIT_COURSE_CONTENT.identifier, course_key)


def _user_is_course_admin(user, course_key):
    """Check the platform's legacy course-team Admin/Instructor role for a course."""
    # pylint: disable=import-error,import-outside-toplevel
    from common.djangoapps.student.roles import CourseInstructorRole
    return CourseInstructorRole(course_key).has_user(user)


def user_can_manage_course_configurations(user, course_key):
    """
    Check whether ``user`` may create and update the reusable configurations of a course.

    The legacy check is the course Admin/Instructor role, not Studio write access, which
    would also let legacy course Staff manage them.
    """
    return _user_can_edit_course_content(user, course_key, legacy_check=_user_is_course_admin)


def user_is_global_staff(user):
    """Check Global Staff access while preserving the prior superuser access."""
    if getattr(user, 'is_superuser', False):
        return True
    # pylint: disable=import-error,import-outside-toplevel
    from common.djangoapps.student.roles import GlobalStaff
    return GlobalStaff().has_user(user)


def get_course_by_id(course_key):  # pragma: nocover
    """
    Import and run `get_course_by_id` from LMS

    Returns None if the provided key is not a CourseKey,
    e.g the block is used in a library learning context.
    """
    # pylint: disable=import-error,import-outside-toplevel
    from openedx.core.lib.courses import get_course_by_id as lms_get_course_by_id
    if isinstance(course_key, CourseKey):
        return lms_get_course_by_id(course_key)
    return None


def user_course_access(*args, **kwargs):  # pragma: nocover
    """
    Import and run `check_course_access` from LMS
    """
    # pylint: disable=import-error,import-outside-toplevel
    from lms.djangoapps.courseware.courses import check_course_access
    return check_course_access(*args, **kwargs)


def batch_get_or_create_externalids(users):  # pragma: nocover
    """
    Given a list of user, returns corresponding external id's

    External ID's are created when a student actually launches
    LTI from LMS. But when providing course member information
    to a third party tool, not every member has External ID's
    available. To create one by one would be a performance issue.
    This method provides a faster way to create ExternalIds in batch.
    """
    # pylint: disable=import-error,import-outside-toplevel
    from openedx.core.djangoapps.external_user_ids.models import ExternalId
    return ExternalId.batch_get_or_create_user_ids(users, 'lti')


def get_course_members(course_key):  # pragma: nocover
    """
    Returns a dict containing all users associated with the given course
    """
    # pylint: disable=import-error,import-outside-toplevel
    from lms.djangoapps.course_api.api import get_course_members as core_get_course_members
    from lms.djangoapps.course_api.exceptions import OverEnrollmentLimitException

    try:
        return core_get_course_members(course_key)
    except OverEnrollmentLimitException as ex:
        raise LtiError('NRPS is not available for {}'.format(course_key)) from ex


def request_cached(func) -> Callable[[Callable], Callable]:
    """
    Import the `request_cached` decorator from LMS and apply it if available.
    """
    try:
        # pylint: disable=import-outside-toplevel
        from openedx.core.lib.cache_utils import request_cached as lms_request_cached
        return lms_request_cached(func)
    except ImportError:
        log.warning("Unable to import `request_cached`. This is normal if running tests.")
        return func


def clean_course_id(model_form: ModelForm) -> CourseKey:  # pragma: nocover
    """
    Import and run `clean_course_id` from LMS
    """
    # pylint: disable=import-error,import-outside-toplevel
    from openedx.core.lib.courses import clean_course_id as lms_clean_course_id
    return lms_clean_course_id(model_form)


def get_event_tracker():  # pragma: nocover
    """
    Import and return LMS event tracking function
    """
    try:
        # pylint: disable=import-outside-toplevel
        from eventtracking import tracker
        return tracker
    except ModuleNotFoundError:
        return None


def _select_supported_forum_role(forum_roles):
    """
    Return supported forum role with stable precedence.
    """
    if 'Group Moderator' in forum_roles:
        return 'Group Moderator'
    if 'Community TA' in forum_roles:
        return 'Community TA'
    return None


def get_forum_role_model():  # pragma: nocover
    """
    Return discussion Role model if available.
    """
    try:
        # pylint: disable=import-outside-toplevel
        from openedx.core.djangoapps.django_comment_common.models import Role
        return Role
    except ImportError:
        return None


def get_user_course_forum_role(user_id, course_id):  # pragma: nocover
    """
    Return exact forum access role for user in course when it maps to LTI 1.3 forum roles.
    """
    target_roles = {'Community TA', 'Group Moderator'}

    try:
        # pylint: disable=import-outside-toplevel
        from django.contrib.auth import get_user_model
        from lms.djangoapps.discussion.django_comment_client.utils import get_user_role_names

        user = get_user_model().objects.get(id=user_id)
        forum_roles = set(get_user_role_names(user, course_id))
        return _select_supported_forum_role(forum_roles)
    except ImportError:
        role_model = get_forum_role_model()
        if role_model is None:
            return None

        user_forum_roles = set(
            role_model.objects.filter(
                users__id=user_id,
                course_id=course_id,
                name__in=target_roles,
            ).values_list('name', flat=True)
        )

        return _select_supported_forum_role(user_forum_roles)


def merge_course_forum_roles(course_id, members):  # pragma: nocover
    """
    Merge supported forum roles into NRPS member role lists.

    Privileged course roles keep precedence over forum roles to match launch behavior.
    """
    target_roles = {'Community TA', 'Group Moderator'}
    privileged_roles = {'staff', 'instructor', 'limited_staff'}

    role_model = get_forum_role_model()
    if role_model is not None:
        forum_roles_by_user = {}
        for user_id, role_name in role_model.objects.filter(
            users__id__in=members.keys(),
            course_id=course_id,
            name__in=target_roles,
        ).values_list('users__id', 'name'):
            forum_roles_by_user.setdefault(user_id, set()).add(role_name)

        for user_id, member in members.items():
            if privileged_roles.intersection(member.get('roles', [])):
                continue

            forum_role = _select_supported_forum_role(forum_roles_by_user.get(user_id, set()))
            if forum_role and forum_role not in member['roles']:
                member['roles'].append(forum_role)

        return members

    for user_id, member in members.items():
        if privileged_roles.intersection(member.get('roles', [])):
            continue

        forum_role = get_user_course_forum_role(user_id, course_id)
        if forum_role and forum_role not in member['roles']:
            member['roles'].append(forum_role)

    return members


def nrps_pii_disallowed():
    """
    Check if platform disallows sharing pii over NRPS
    """
    return (hasattr(settings, 'LTI_NRPS_DISALLOW_PII') and
            settings.LTI_NRPS_DISALLOW_PII is True)


def get_signal_handler():  # pragma: nocover
    """
    Import the signal handler from LMS
    """
    try:
        # pylint: disable=import-outside-toplevel
        from xmodule.modulestore.django import SignalHandler
        return SignalHandler
    except ImportError:
        return None


def yield_dynamic_block_descendants(block, user_id):  # pragma: nocover
    """
    Import and run `yield_dynamic_block_descendants` from LMS
    """
    try:
        # pylint: disable=import-outside-toplevel,redefined-outer-name
        from common.djangoapps.util.block_utils import yield_dynamic_block_descendants
        return yield_dynamic_block_descendants(block, user_id)
    except ImportError:
        return None


def _get_studio_course_candidates(request):
    """Return CMS course candidates, without applying caller-controlled filters."""
    # pylint: disable=import-error,import-outside-toplevel
    from cms.djangoapps.contentstore.views.course import get_courses_accessible_to_user
    return get_courses_accessible_to_user(request)[0]


def _course_display_name(course, course_key):
    """Return the course's human display name with a stable, non-private fallback."""
    for attribute in ('display_name', 'display_name_with_default'):
        value = getattr(course, attribute, None)
        if isinstance(value, str) and value and not value.isspace():
            return value
    return course_key


def get_course_display_names(course_keys):
    """Return display names for already authorized course keys in one batch.

    Callers pass only keys from a permission-filtered catalog or visible rows, so
    this one batch query never widens scope metadata beyond what the actor may see.
    Malformed stored keys are skipped; parsed keys avoid reparsing in the query.
    """
    parsed_keys = set()
    for course_key in course_keys or ():
        try:
            parsed_keys.add(CourseKey.from_string(course_key))
        except InvalidKeyError:
            continue
    if not parsed_keys:
        return {}
    # pylint: disable=import-error,import-outside-toplevel
    from openedx.core.djangoapps.content.course_overviews.models import CourseOverview

    names = {}
    for course in CourseOverview.get_all_courses(course_keys=parsed_keys):
        course_key = str(course.id)
        names[course_key] = _course_display_name(course, course_key)
    return names


def get_course_keys_for_org(org):
    """Return a lazy flat queryset of overview course keys for one org.

    CourseOverview.id is a CourseKeyField stored as text, matching the reusable
    context_key column; clearing ordering keeps it suitable as an IN subquery.
    """
    # pylint: disable=import-error,import-outside-toplevel
    from openedx.core.djangoapps.content.course_overviews.models import CourseOverview

    return CourseOverview.get_all_courses(orgs=[org]).order_by().values_list('id', flat=True)


def get_organization_display_names(organization_keys):
    """Return untrimmed names for requested active organizations keyed by lowercase short name.

    Uses the organizations model directly so display enrichment does not load the
    full registry. Missing, blank or non-string names and ambiguous case-only
    short-name matches are omitted.
    """
    keys = {
        key.lower() for key in organization_keys
        if isinstance(key, str) and key.strip()
    }
    if not keys:
        return {}
    # pylint: disable=import-error,import-outside-toplevel
    from django.db.models.functions import Lower
    from organizations.models import Organization

    rows = (
        Organization.objects.filter(active=True)
        .annotate(normalized_short_name=Lower('short_name'))
        .filter(normalized_short_name__in=keys)
        .values_list('normalized_short_name', 'name')
    )
    names = {}
    seen = set()
    ambiguous = set()
    for normalized_short_name, name in rows:
        if not isinstance(normalized_short_name, str):
            continue
        normalized_key = normalized_short_name.lower()
        if normalized_key in ambiguous:
            continue
        if normalized_key in seen:
            names.pop(normalized_key, None)
            ambiguous.add(normalized_key)
            continue
        seen.add(normalized_key)
        if isinstance(name, str) and name and not name.isspace():
            names[normalized_key] = name
    return names


def get_studio_accessible_course_keys(user):
    """Return distinct normal course keys whose reusable configurations ``user`` may list and read.

    CMS's catalog method takes a request and applies GET filters, so construct a
    clean request rather than forwarding the catalog endpoint's query string. Its
    results are candidates, not authorization decisions: CMS can fall back to
    listing every course, and it includes AuthZ courses the user can only view. Each
    key is re-checked for ``courses.edit_course_content``, or for legacy Studio read
    access when AuthZ is off for the course or missing from the platform.
    """
    if not getattr(user, 'is_authenticated', False):
        return []

    # pylint: disable=import-error,import-outside-toplevel
    from ccx_keys.locator import CCXLocator
    from common.djangoapps.student.auth import has_studio_read_access
    from django.http import HttpRequest
    from opaque_keys.edx.locator import CourseLocator

    request = HttpRequest()
    request.user = user
    candidates = _get_studio_course_candidates(request)

    # A CCXLocator subclasses CourseLocator, so reject that special key type
    # explicitly. Library keys are not CourseLocators either.
    course_keys = {
        course_key
        for course in candidates
        if isinstance((course_key := getattr(course, 'id', None)), CourseLocator)
        if not isinstance(course_key, CCXLocator)
    }
    return sorted(
        (
            course_key for course_key in course_keys
            if _user_can_edit_course_content(user, course_key, legacy_check=has_studio_read_access)
        ),
        key=str,
    )
