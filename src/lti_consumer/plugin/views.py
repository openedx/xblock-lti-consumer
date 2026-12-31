"""
LTI consumer plugin passthrough views
"""
import logging
import sys
import urllib.parse

import jwt
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.utils.crypto import get_random_string
from django.views.decorators.clickjacking import xframe_options_exempt, xframe_options_sameorigin
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
from django_filters.rest_framework import DjangoFilterBackend
from edx_django_utils.cache import TieredCache, get_cache_key
from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import UsageKey
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.status import HTTP_200_OK, HTTP_400_BAD_REQUEST, HTTP_403_FORBIDDEN, HTTP_404_NOT_FOUND

from lti_consumer.api import get_lti_pii_sharing_state_for_course, validate_lti_1p3_launch_data
from lti_consumer.exceptions import ExternalConfigurationNotFound, LtiError
from lti_consumer.filters import get_external_config_from_filter
from lti_consumer.lti_1p3.consumer import LtiConsumer1p3, LtiProctoringConsumer
from lti_consumer.lti_1p3.exceptions import (
    BadJwtSignature,
    InvalidClaimValue,
    Lti1p3Exception,
    LtiDeepLinkingContentTypeNotSupported,
    MalformedJwtToken,
    MissingRequiredClaim,
    NoSuitableKeys,
    TokenSignatureExpired,
    UnknownClientId,
    UnsupportedGrantType,
)
from lti_consumer.lti_1p3.extensions.rest_framework.authentication import Lti1p3ApiAuthentication
from lti_consumer.lti_1p3.extensions.rest_framework.constants import LTI_DL_CONTENT_TYPE_SERIALIZER_MAP
from lti_consumer.lti_1p3.extensions.rest_framework.parsers import LineItemParser, LineItemScoreParser
from lti_consumer.lti_1p3.extensions.rest_framework.permissions import (
    LtiAgsPermissions,
    LtiNrpsContextMembershipsPermissions,
)
from lti_consumer.lti_1p3.extensions.rest_framework.renderers import (
    LineItemRenderer,
    LineItemResultsRenderer,
    LineItemScoreRenderer,
    LineItemsRenderer,
    MembershipResultRenderer,
)
from lti_consumer.lti_1p3.extensions.rest_framework.serializers import (
    LtiAgsLineItemSerializer,
    LtiAgsResultSerializer,
    LtiAgsScoreSerializer,
    LtiNrpsContextMembershipBasicSerializer,
    LtiNrpsContextMembershipPIISerializer,
)
from lti_consumer.lti_1p3.extensions.rest_framework.utils import IgnoreContentNegotiation
from lti_consumer.models import Lti1p3Passport, LtiAgsLineItem, LtiConfiguration, LtiDlContentItem
from lti_consumer.plugin import compat
from lti_consumer.signals.signals import LTI_1P3_PROCTORING_ASSESSMENT_STARTED
from lti_consumer.track import track_event
from lti_consumer.utils import _, get_data_from_cache, get_lti_1p3_context_types_claim, get_lti_api_base


def _build_url_with_query(request, query_params):
    """
    Build an absolute URL from the request path, merging current query parameters
    and overriding/removing keys as specified.

    Args:
        request: DRF request object.
        query_params: dict of query parameter key/value pairs to set.
            Keys set to ``None`` are removed from the result.

    Returns:
        str: Absolute URL with the resulting query parameters.
    """
    base_url = request.build_absolute_uri(request.path)
    # Start from current query params and apply overrides/removals.
    # Use .dict() (not dict()) to get single values from MultiValueDict.
    merged = request.query_params.dict()
    for key, value in query_params.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    if merged:
        return f"{base_url}?{urllib.parse.urlencode(merged)}"
    return base_url


def _format_link_header(url, rel):
    """
    Format an RFC 8288 Link header value.

    Args:
        url: The target URL.
        rel: The link relation type (e.g. 'next').

    Returns:
        str: Formatted Link header value.
    """
    return f'<{url}>; rel="{rel}"'


def _parse_positive_int(value, default=None):
    """
    Parse *value* (a string or ``None``) as a positive integer.

    Returns *default* if *value* is ``None``, not an integer, or
    non-positive.

    Args:
        value: Raw string or ``None``.
        default: Fallback value (default ``None``).

    Returns:
        int or *default*.
    """
    if value is None:
        return default
    try:
        parsed = int(value)
    except (ValueError, TypeError):
        return default
    if parsed <= 0:
        return default
    return parsed


log = logging.getLogger(__name__)


def _custom_parameter_names(custom_parameters):
    """
    Return just the names of the custom parameters, for logging.

    The values are not logged: parameter processors put per-learner data in them by design,
    `${...}` templates resolve to things like an email, and a static parameter is a common
    place for a tool credential.

    Anything that is not a dict has no names to take. This is logged before
    `set_custom_parameters` runs, which is what rejects a non-dict for the launch itself, so
    the check keeps the logging from being the first thing to fail.
    """
    if isinstance(custom_parameters, dict):
        return list(custom_parameters.keys())
    return []


def _truncate_for_log(value, max_len=200):
    """
    Stringify `value`, escape newlines and carriage returns, then truncate to `max_len`
    characters.

    Escaping keeps a tool-supplied value from forging additional, fake-looking log lines, and
    truncating keeps an oversized one from blowing up the line. The order matters: escaping
    after truncating would let `max_len` newlines expand back out to `2 * max_len` characters.
    """
    return str(value).replace('\n', '\\n').replace('\r', '\\r')[:max_len]


def has_block_access(user, block, course_key):
    """
    Checks if a user has access to given xblock.

    ``has_access`` doesn't checks for course enrollment. On the otherhand, ``get_course_with_access``
    only checks for the course itself. There is no way to check access for specific xblock. This function
    has been created to perform a combination of check for both enrollment and access for specific xblock.

    Args:
        user: User Object
        block: xblock Object to check permission for
        course_key: A course_key specifying which course run this access is for.

    Returns:
        bool: True if user has access, False otherwise.
    """
    # Get the course
    course = compat.get_course_by_id(course_key)

    # Check if user is authenticated & enrolled
    course_access = compat.user_course_access(course, user, 'load', check_if_enrolled=True, check_if_authenticated=True)

    # Check if user has access to xblock
    block_access = compat.user_has_access(user, 'load', block, course_key)

    # Return True if the user has access to xblock and is enrolled in that specific course.
    return course_access and block_access


@require_http_methods(["GET"])
def public_keyset_endpoint(
    request,
    usage_id=None,
    passport_id=None,
    external_app=None,
    external_slug=None,
):
    """
    Gate endpoint to fetch public keysets from a problem

    This is basically a passthrough function that uses the
    OIDC response parameter `login_hint` to locate the block
    and run the proper handler.

    Arguments:
        passport_id (UUID): passport_id of the Lti1p3Passport
        usage_id (UsageKey): location of the Block
        external_app (str): App name of the external LTI configuration
        external_slug (str): Slug of the external LTI configuration.

    Returns:
        JsonResponse or Http404
    """
    external_id = f"{external_app}:{external_slug}"

    try:
        version = None
        public_jwk = {}
        if usage_id:
            lti_config = LtiConfiguration.objects.get(location=UsageKey.from_string(usage_id))
            version = lti_config.version
            public_jwk = lti_config.lti_1p3_public_jwk
        elif passport_id:
            lti_passport = Lti1p3Passport.objects.get(passport_id=passport_id)
            public_jwk = lti_passport.lti_1p3_public_jwk
            # TODO: move version inside passport from config
            # We just need any lti_config that is using this passport to check version
            lti_config = LtiConfiguration.objects.filter(lti_1p3_passport=lti_passport).first()
            version = lti_config.version
        elif external_app and external_slug:
            lti_config = get_external_config_from_filter({}, external_id)

            if not lti_config:
                raise ExternalConfigurationNotFound("External LTI configuration not found")

            version = lti_config.get("version")
            public_jwk = lti_config.get("lti_1p3_public_jwk", {})

        if version is None or version != LtiConfiguration.LTI_1P3:
            raise LtiError(
                "LTI Error: LTI 1.1 blocks do not have a public keyset endpoint."
            )

        # Retrieve block's Public JWK
        # The underlying method will generate a new Private-Public Pair if one does
        # not exist, and retrieve the values.
        response = JsonResponse(public_jwk)
        response['Content-Disposition'] = 'attachment; filename=keyset.json'
        return response
    except (
        InvalidKeyError,
        LtiConfiguration.DoesNotExist,
        Lti1p3Passport.DoesNotExist,
        ExternalConfigurationNotFound,
        LtiError,
    ) as exc:
        log.info(
            "Error while retrieving keyset for ID %s: %s",
            usage_id or passport_id or external_id,
            exc,
            exc_info=True,
        )
        raise Http404 from exc


@require_http_methods(["GET", "POST"])
@xframe_options_exempt
@csrf_exempt
def launch_gate_endpoint(request, suffix=None):  # pylint: disable=unused-argument
    """
    Receives an LTI 1.3 authentication request from an LTI tool and returns an LTI 1.3 authentication response.
    The authentication request and the authentication response are the second and third steps of the OpenID Connect
    Launch Flow, respectively. The authentication response contains the LTI message and is the LTI launch.

    Returns a response containing an auto-submitting form that directs the browser to make a POST to the Tool.

    Query Parameters:
    * lti_message_hint (REQUIRED): a value used as a cache key to retrieved a cached instance of Lti1p3LaunchData
    * login_hint (REQUIRED): an identifier for the user that initiated the launch; it is stable and unique to the issuer
    """
    # pylint: disable=too-many-statements
    request_params = request.GET if request.method == 'GET' else request.POST

    lti_message_hint = request_params.get('lti_message_hint')
    if not lti_message_hint:
        error_msg = 'The lti_message_hint is missing or empty.'
        log.info(error_msg)
        return render(
            request,
            'html/lti_launch_error.html',
            context={"error_msg": error_msg},
            status=HTTP_400_BAD_REQUEST
        )

    login_hint = request_params.get('login_hint')
    if not login_hint:
        error_msg = 'The login_hint is missing or empty.'
        log.info(error_msg)
        return render(
            request,
            'html/lti_launch_error.html',
            context={"error_msg": error_msg},
            status=HTTP_400_BAD_REQUEST
        )

    launch_data = get_data_from_cache(lti_message_hint)
    if not launch_data:
        error_msg = (
            f'Unable to find record of an OIDC launch for the provided lti_message_hint: {lti_message_hint}'
        )
        log.warning(error_msg)
        return render(
            request,
            'html/lti_launch_error.html',
            context={"error_msg": error_msg},
            status=HTTP_400_BAD_REQUEST
        )

    is_valid, validation_messages = validate_lti_1p3_launch_data(launch_data)
    if not is_valid:
        validation_message = " ".join(validation_messages)
        error_msg = f"The Lti1p3LaunchData is not valid. {validation_message}"
        log.error(error_msg)
        return render(
            request,
            'html/lti_launch_error.html',
            context={"error_msg": error_msg},
            status=HTTP_400_BAD_REQUEST
        )

    config_id = launch_data.config_id
    try:
        lti_config = LtiConfiguration.objects.get(
            config_id=config_id
        )
    except (LtiConfiguration.DoesNotExist, ValidationError) as exc:
        log.error("Invalid config_id '%s' for LTI 1.3 Launch callback", config_id)
        raise Http404 from exc

    if lti_config.version != LtiConfiguration.LTI_1P3:
        error_msg = f"The LTI Version of the following configuration is not LTI 1.3: {lti_config}"
        log.error(error_msg)
        return render(
            request,
            'html/lti_launch_error.html',
            context={"error_msg": error_msg},
            status=HTTP_404_NOT_FOUND
        )

    context = {}

    try:
        lti_consumer = lti_config.get_lti_consumer()

        # Set sub and roles claims.
        user_id = launch_data.external_user_id if launch_data.external_user_id else launch_data.user_id
        user_role = launch_data.user_role

        custom_parameter_names = _custom_parameter_names(launch_data.custom_parameters)

        log.debug(
            'LTI 1.3 launch data retrieved for lti_message_hint=%s: config_id=%s resource_link_id=%s '
            'message_type=%s user_id=%s user_role=%s context_id=%s context_type=%s has_name=%s '
            'has_email=%s has_preferred_username=%s custom_parameter_names=%s '
            'deep_linking_content_item_id=%s.',
            _truncate_for_log(lti_message_hint),
            config_id,
            launch_data.resource_link_id,
            launch_data.message_type,
            user_id,
            user_role,
            launch_data.context_id,
            launch_data.context_type,
            bool(launch_data.name),
            bool(launch_data.email),
            bool(launch_data.preferred_username),
            custom_parameter_names,
            launch_data.deep_linking_content_item_id,
        )

        lti_consumer.set_user_data(
            user_id=user_id,
            role=user_role,
            full_name=launch_data.name,
            email_address=launch_data.email,
            preferred_username=launch_data.preferred_username,
        )

        # Set resource_link claim.
        lti_consumer.set_resource_link_claim(launch_data.resource_link_id)

        # Set launch_presentation claim.
        lti_consumer.set_launch_presentation_claim(
            document_target=launch_data.launch_presentation_document_target,
            return_url=launch_data.launch_presentation_return_url
        )

        # Set optional context claim, if supplied.
        context_type = launch_data.context_type
        context_types_claim = None

        if context_type:
            try:
                context_types_claim = get_lti_1p3_context_types_claim(context_type)
            except ValueError:
                error_msg = (
                    f"The context_type key {context_type} in the launch "
                    f"data does not represent a valid context_type."
                )
                log.error(error_msg)
                return render(
                    request,
                    'html/lti_launch_error.html',
                    context={"error_msg": error_msg},
                    status=HTTP_400_BAD_REQUEST
                )

        lti_consumer.set_context_claim(
            launch_data.context_id,
            context_types_claim,
            launch_data.context_title,
            launch_data.context_label,
        )

        # Retrieve preflight response.
        preflight_response = request_params.dict()

        log.debug(
            # state/nonce are single-use, tool-generated correlation values (not credentials) --
            # logging them lets a specific launch attempt be matched against the tool's own logs.
            'LTI 1.3 authentication request (preflight response) received from tool for config_id=%s: '
            'redirect_uri=%s client_id=%s state=%s nonce=%s response_type=%s response_mode=%s '
            'scope=%s prompt=%s.',
            config_id,
            _truncate_for_log(preflight_response.get('redirect_uri')),
            _truncate_for_log(preflight_response.get('client_id')),
            _truncate_for_log(preflight_response.get('state')),
            _truncate_for_log(preflight_response.get('nonce')),
            _truncate_for_log(preflight_response.get('response_type')),
            _truncate_for_log(preflight_response.get('response_mode')),
            _truncate_for_log(preflight_response.get('scope')),
            _truncate_for_log(preflight_response.get('prompt')),
        )

        # Set LTI Launch URL.
        context.update({'launch_url': preflight_response.get("redirect_uri")})

        # Set LTI custom properties claim.
        if launch_data.custom_parameters:
            lti_consumer.set_custom_parameters(launch_data.custom_parameters)

        # Modify LTI launch parameters depending on launch type.
        # Deep Linking Launch - Configuration flow launched by
        # course creators to set up content.
        deep_linking_content_item_id = launch_data.deep_linking_content_item_id

        if launch_data.message_type == 'LtiDeepLinkingRequest' and lti_consumer.dl:
            # Check if the user is staff before LTI doing deep linking launch.
            # If not, raise exception and display error page
            if user_role not in ['instructor', 'staff']:
                raise AssertionError('Deep Linking can only be performed by instructors and staff.')

        # Deep Linking ltiResourceLink content presentation
        # When content type is `ltiResourceLink`, the tool will be launched with
        # different parameters, set by instructors when running the DL configuration flow.
        elif deep_linking_content_item_id and lti_consumer.dl:
            # Retrieve Deep Linking parameters using the  parameter.
            content_item = lti_config.ltidlcontentitem_set.get(pk=deep_linking_content_item_id)
            # Only filter DL content item from content item set in the same LTI configuration.
            # This avoids a malicious user to input a random LTI id and perform LTI DL
            # content launches outside the scope of its configuration.
            dl_params = content_item.attributes

            # Modify LTI launch and set ltiResourceLink parameters
            lti_consumer.set_dl_content_launch_parameters(
                url=dl_params.get('url'),
                custom=dl_params.get('custom')
            )

        if launch_data.message_type == 'LtiStartProctoring':
            # In the synchronizer token method of CSRF protection, the anti-CSRF token must be stored on the server.
            session_data_key = get_cache_key(
                app="lti",
                key="session_data",
                user_id=launch_data.user_id,
                resource_link_id=launch_data.resource_link_id
            )

            session_data = get_data_from_cache(session_data_key)
            if not session_data:
                session_data = get_random_string(32)
                TieredCache.set_all_tiers(session_data_key, session_data)

            lti_consumer.set_proctoring_data(
                attempt_number=launch_data.proctoring_launch_data.attempt_number,
                session_data=session_data,
                start_assessment_url=launch_data.proctoring_launch_data.start_assessment_url,
                assessment_control_url=launch_data.proctoring_launch_data.assessment_control_url,
                assessment_control_actions=launch_data.proctoring_launch_data.assessment_control_actions,
            )
        elif launch_data.message_type == 'LtiEndAssessment':
            lti_consumer.set_proctoring_data(
                attempt_number=launch_data.proctoring_launch_data.attempt_number,
            )

        # Update context with LTI launch parameters
        context.update({
            "preflight_response": preflight_response,
            "launch_request": lti_consumer.generate_launch_request(
                preflight_response=preflight_response,
            )
        })
        event = {
            'lti_version': lti_config.version,
            'user_roles': user_role,
            'launch_url': context['launch_url']
        }
        track_event('xblock.launch_request', event)

        log.debug(
            'LTI 1.3 launch handed off to browser for config_id=%s resource_link_id=%s user_id=%s '
            'launch_url=%s: Open edX finished building the launch successfully; any failure past this '
            "point happens in the browser-to-tool POST and on the tool's own server, outside these logs.",
            config_id,
            launch_data.resource_link_id,
            user_id,
            context['launch_url'],
        )

        return render(request, 'html/lti_1p3_launch.html', context)
    except Lti1p3Exception as exc:
        resource_link_id = launch_data.resource_link_id
        error_msg = f"Error preparing LTI 1.3 launch for resource with resource_link_id {resource_link_id}: {exc}"
        log.warning(
            "Error preparing LTI 1.3 launch for resource with resource_link_id %r: %s",
            resource_link_id,
            exc,
            exc_info=True
        )
        context.update({"error_msg": error_msg})
        return render(request, 'html/lti_launch_error.html', context, status=HTTP_400_BAD_REQUEST)
    except AssertionError as exc:
        resource_link_id = launch_data.resource_link_id
        log.warning(
            "Permission on resource with resource_link_id %r denied for user %r: %s",
            resource_link_id,
            user_id,
            exc,
            exc_info=True
        )
        return render(request, 'html/lti_1p3_permission_error.html', context, status=HTTP_403_FORBIDDEN)


@csrf_exempt
@xframe_options_sameorigin
@require_http_methods(["POST"])
def access_token_endpoint(
    request,
    passport_id=None,
    usage_id=None,
    external_app=None,
    external_slug=None,
):
    """
    Gate endpoint to enable tools to retrieve access tokens for the LTI 1.3 tool.

    This endpoint is only valid when a LTI 1.3 tool is being used.

    Arguments:
        passport_id (UUID): passport_id of the Lti1p3Passport
        usage_id (UsageKey): location of the Block
        external_app (str): App name of the external LTI configuration
        external_slug (str): Slug of the external LTI configuration.

    Returns:
        JsonResponse or Http404

    References:
        Success: https://tools.ietf.org/html/rfc6749#section-4.4.3
        Failure: https://tools.ietf.org/html/rfc6749#section-5.2
    """
    external_id = f"{external_app}:{external_slug}"

    try:
        version = None
        lti_consumer = None
        if usage_id:
            lti_config = LtiConfiguration.objects.get(location=UsageKey.from_string(usage_id))
            version = lti_config.version
            lti_consumer = lti_config.get_lti_consumer()
        elif passport_id:
            lti_passport = Lti1p3Passport.objects.get(passport_id=passport_id)
            # TODO: move version inside passport from config
            # We just need any lti_config that is using this passport to check version
            lti_config = LtiConfiguration.objects.filter(lti_1p3_passport=lti_passport).first()
            version = lti_config.version
            lti_consumer = LtiConsumer1p3(
                iss=get_lti_api_base(),
                lti_oidc_url=None,
                lti_launch_url=None,
                client_id=lti_passport.lti_1p3_client_id,
                deployment_id=None,
                rsa_key=lti_passport.lti_1p3_private_key,
                rsa_key_id=lti_passport.lti_1p3_private_key_id,
                redirect_uris=None,
                tool_key=lti_passport.lti_1p3_tool_public_key,
                tool_keyset_url=lti_passport.lti_1p3_tool_keyset_url,
            )
        elif external_app and external_slug:
            lti_config = get_external_config_from_filter({}, external_id)

            if not lti_config:
                raise ExternalConfigurationNotFound("External LTI configuration not found")

            version = lti_config.get("version")
            # External LTI configurations don't have a get_lti_consumer method
            # so we initialize the LtiConsumer1p3 class using the external config data.
            lti_consumer = LtiConsumer1p3(
                iss=get_lti_api_base(),
                lti_oidc_url=None,
                lti_launch_url=None,
                client_id=lti_config.get("lti_1p3_client_id"),
                deployment_id=None,
                rsa_key=lti_config.get("lti_1p3_private_key"),
                rsa_key_id=lti_config.get("lti_1p3_private_key_id"),
                redirect_uris=None,
                tool_key=lti_config.get("lti_1p3_tool_public_key"),
                tool_keyset_url=lti_config.get("lti_1p3_tool_keyset_url"),
            )
    except (
        InvalidKeyError,
        LtiConfiguration.DoesNotExist,
        Lti1p3Passport.DoesNotExist,
        ExternalConfigurationNotFound,
    ) as exc:
        log.info(
            "Error while retrieving access token for ID %s: %s",
            usage_id or passport_id or external_id,
            exc,
            exc_info=True,
        )
        raise Http404 from exc

    if version is None or version != LtiConfiguration.LTI_1P3:
        return JsonResponse({"error": "invalid_lti_version"}, status=HTTP_404_NOT_FOUND)

    if lti_consumer is None:
        return JsonResponse({"error": "lti_consumer_not_initialized"}, status=HTTP_404_NOT_FOUND)

    try:
        token = lti_consumer.access_token(
            dict(urllib.parse.parse_qsl(
                request.body.decode('utf-8'),
                keep_blank_values=True
            ))
        )
        return JsonResponse(token)
    except Exception:  # pylint: disable=broad-except
        exc_info = sys.exc_info()

        # Handle errors and return a proper response
        if exc_info[0] == MissingRequiredClaim:
            # Missing request attributes
            return JsonResponse({"error": "invalid_request"}, status=HTTP_400_BAD_REQUEST)
        elif exc_info[0] in (MalformedJwtToken, TokenSignatureExpired, jwt.exceptions.DecodeError):
            # Triggered when a invalid grant token is used
            return JsonResponse({"error": "invalid_grant"}, status=HTTP_400_BAD_REQUEST)
        elif exc_info[0] in (NoSuitableKeys, UnknownClientId,
                             jwt.exceptions.InvalidSignatureError,
                             KeyError, AttributeError):
            # Client ID is not registered in the block or
            # isn't possible to validate token using available keys.
            return JsonResponse({"error": "invalid_client"}, status=HTTP_400_BAD_REQUEST)
        elif exc_info[0] == UnsupportedGrantType:
            return JsonResponse({"error": "unsupported_grant_type"}, status=HTTP_400_BAD_REQUEST)
        else:
            return JsonResponse({"error": "unidentified_error"}, status=HTTP_400_BAD_REQUEST)


# Post from external tool that doesn't
# have access to CSRF tokens
@csrf_exempt
# This URL should work inside an iframe
@xframe_options_sameorigin
# Post only, as required by LTI-DL Specification
@require_http_methods(["POST"])
def deep_linking_response_endpoint(request, lti_config_id=None):
    """
    Deep Linking response endpoint where tool can send back Deep Linking
    content selected by instructions in the tool's UI.

    For this feature to work, the LMS session cookies need to be Secure
    and have the `SameSite` attribute set to `None`, otherwise we won't
    be able to check user permissions.
    """
    try:
        # Retrieve LTI configuration
        lti_config = LtiConfiguration.objects.get(id=lti_config_id)

        # Get LTI consumer
        lti_consumer = lti_config.get_lti_consumer()

        # Validate Deep Linking return message and return decoded message
        content_items = lti_consumer.check_and_decode_deep_linking_token(
            request.POST.get("JWT")
        )

        # Check if the user has sufficient permissions to
        # save LTI Deep Linking content through the student.auth API.
        course_key = lti_config.location.course_key
        if not compat.user_has_studio_write_access(request.user, course_key):
            raise PermissionDenied()

        # On a transaction, clear older DeepLinking selections, then
        # verify and save each content item passed from the tool.
        with transaction.atomic():
            # Erase older deep linking selection
            LtiDlContentItem.objects.filter(lti_configuration=lti_config).delete()

            for content_item in content_items:
                content_type = content_item.get('type')

                # Retrieve serializer (or raise)
                # pylint: disable=consider-iterating-dictionary
                if content_type not in LTI_DL_CONTENT_TYPE_SERIALIZER_MAP.keys():
                    raise LtiDeepLinkingContentTypeNotSupported()
                serializer_cls = LTI_DL_CONTENT_TYPE_SERIALIZER_MAP[content_type]

                # Validate content item data
                serializer = serializer_cls(data=content_item)
                serializer.is_valid(raise_exception=True)

                # Save content item
                LtiDlContentItem.objects.create(
                    lti_configuration=lti_config,
                    content_type=content_type,
                    attributes=serializer.validated_data,
                )

        # Display sucess page to indicate that LTI DL Content was
        # saved successfully and auto-close after a few seconds.
        return render(request, 'html/lti-dl/dl_response_saved.html')

    # If LtiConfiguration doesn't exist, error with 404 status.
    except LtiConfiguration.DoesNotExist as exc:
        log.info("LtiConfiguration %r does not exist: %s", lti_config_id, exc)
        raise Http404 from exc
    # If the deep linking content type is not supported
    except LtiDeepLinkingContentTypeNotSupported as exc:
        log.info("One of the selected LTI Content Types is not supported: %s", exc)
        return render(
            request,
            'html/lti-dl/dl_response_error.html',
            {"error": _("The selected content type is not supported by Open edX.")},
            status=400
        )
    # Bad JWT message, invalid token, or any other message validation issues
    except (Lti1p3Exception, PermissionDenied, jwt.exceptions.DecodeError) as exc:
        log.warning(
            "Permission on LTI Config %r denied for user %r: %s",
            lti_config,
            request.user,
            exc,
        )
        return render(
            request,
            'html/lti-dl/dl_response_error.html',
            {
                "error": _("You don't have access to save LTI Content Items."),
                "explanation": _("Please check that you have course staff permissions "
                                 "and double check this block's LTI settings."),
            },
            status=403
        )


@require_http_methods(['GET'])
@xframe_options_sameorigin
def deep_linking_content_endpoint(request, lti_config_id):
    """
    Deep Linking endpoint for rendering Deep Linking Content Items.
    """
    launch_data_key = request.GET.get("launch_data_key")
    if not launch_data_key:
        error_msg = 'The launch_data_key query param in the request is missing or empty.'
        log.info(error_msg)
        return render(
            request,
            'html/lti_launch_error.html',
            context={"error_msg": error_msg},
            status=HTTP_400_BAD_REQUEST
        )

    launch_data = get_data_from_cache(launch_data_key)
    if not launch_data:
        error_msg = f'There was a cache miss during an LTI 1.3 launch when using the cache_key {launch_data_key}.'
        log.warning(error_msg)
        return render(
            request,
            'html/lti_launch_error.html',
            context={"error_msg": error_msg},
            status=HTTP_400_BAD_REQUEST
        )
    try:
        # Get LTI Configuration
        lti_config = LtiConfiguration.objects.get(id=lti_config_id)
    except LtiConfiguration.DoesNotExist as exc:
        log.info("LtiConfiguration %r does not exist: %s", lti_config_id, exc)
        raise Http404 from exc

    # check if user has proper access
    block = compat.load_block_as_user(lti_config.location)
    if not has_block_access(request.user, block, lti_config.location.course_key):
        log.warning(
            "Permission on LTI Config %r denied for user %r.",
            lti_config_id,
            request.user,
        )
        raise PermissionDenied

    # Get all LTI-DL contents
    content_items = LtiDlContentItem.objects.filter(lti_configuration=lti_config)

    # If no LTI-DL contents found for current configuration, throw 404 error
    if not content_items.exists():
        log.info("There's no Deep linking content for LTI configuration %s.", lti_config)
        raise Http404

    # Render LTI-DL contents
    return render(request, 'html/lti-dl/render_dl_content.html', {
        'content_items': content_items,
        'block': block,
        'launch_data': launch_data,
    })


# Fields that may carry PII or arbitrary tool-supplied free text (a persistent external user
# identifier, and a free-text comment). Logged as a length only, never their content -- the rest
# of the AGS fields are grading metadata (scores, progress enums, resource ids) safe to log as-is.
_AGS_REDACTED_LOG_FIELDS = frozenset({'userId', 'comment'})


def _ags_field_value(payload, field, max_len=200):
    """
    Return a log-safe representation of `field` from an AGS request payload.

    Escaped and truncated by `_truncate_for_log`. Returns 'n/a' if `payload` does not support
    key lookup at all, and 'missing' if the key is absent -- as opposed to an explicit `null`,
    which is logged as 'None', so the two remain distinguishable (e.g. an AGS "erase score"
    request explicitly nulls `scoreGiven` rather than omitting it). Fields in
    `_AGS_REDACTED_LOG_FIELDS` are logged as a length only, and follow the same convention:
    'missing', 'None', or '<N chars>'.
    """
    if not hasattr(payload, 'get'):
        return 'n/a'
    if field not in payload:
        return 'missing'
    value = payload.get(field)
    if field in _AGS_REDACTED_LOG_FIELDS:
        return 'None' if value is None else f'<{len(str(value))} chars>'
    return _truncate_for_log(value, max_len)


def _ags_payload_keys(payload, max_keys=20, max_len=50):
    """
    Return a log-safe list of the payload's top-level keys.

    The keys come straight from the tool, so they get the same escaping as values -- an
    unescaped newline in a key forges a second log line just as well as one in a value -- and
    the list is capped so a payload with very many keys can't blow up the line by count.
    """
    if not hasattr(payload, 'keys'):
        return []
    all_keys = list(payload.keys())
    keys = [_truncate_for_log(key, max_len) for key in all_keys[:max_keys]]
    if len(all_keys) > max_keys:
        keys.append(f'<+{len(all_keys) - max_keys} more>')
    return keys


def _summarize_ags_error(response_data, max_len=200):
    """
    Build a short, log-safe summary of a DRF AGS error response body: for each
    top-level key, the first error message escaped and truncated by `_truncate_for_log`,
    so a malformed or huge tool-supplied payload can't blow up or forge a log line.
    """
    if isinstance(response_data, dict):
        summary = {}
        for key, value in response_data.items():
            if isinstance(value, (list, tuple)) and value:
                summary[key] = _truncate_for_log(value[0], max_len)
            else:
                summary[key] = _truncate_for_log(value, max_len)
        return summary
    return _truncate_for_log(response_data, max_len)


class LtiAgsLineItemViewset(viewsets.ModelViewSet):
    """
    LineItem endpoint implementation from LTI Advantage.

    See full documentation at:
    https://www.imsglobal.org/spec/lti-ags/v2p0#line-item-service
    """
    serializer_class = LtiAgsLineItemSerializer
    pagination_class = None

    # Custom permission classes for LTI APIs
    authentication_classes = [Lti1p3ApiAuthentication]
    permission_classes = [LtiAgsPermissions]

    # Renderer/parser classes to accept LTI AGS content types
    renderer_classes = [
        LineItemsRenderer,
        LineItemRenderer,
    ]
    parser_classes = [LineItemParser]

    # Filters
    filter_backends = [DjangoFilterBackend]
    filterset_fields = [
        'resource_link_id',
        'resource_id',
        'tag'
    ]

    def initial(self, request, *args, **kwargs):
        """
        Log every incoming LTI AGS request (line item list/create/read/update/delete, score
        submission, result retrieval), in two parts.

        What is known from the URL and method is logged first, at INFO, before authentication
        and permission checks run, so a request is logged even when the tool's credentials turn
        out to be invalid. With the response line in `finalize_response` that gives one
        request/response pair per AGS call at INFO, which is what a 403 or a silently dropped
        grade has to be matched against.

        The payload itself is DEBUG -- it is the detail an operator turns on while debugging a
        specific tool. It is also read only after `super().initial()`, because reading
        `request.data` is what makes DRF parse the body: doing that first would turn an
        unparseable body or a wrong Content-Type into a 400/415 before authentication could
        return 401, and the parse error would be raised from inside the logging call itself --
        losing the log line for exactly the malformed request worth having one for.
        """
        # Logged before authentication and throttling, straight off the URL. `lti_config_id`
        # is `[-\w]+` so it cannot carry a newline, but it is unbounded in length; `pk` uses
        # DRF's default `[^/.]+` lookup, which does match a decoded newline.
        lti_config_id = _truncate_for_log(self.kwargs.get('lti_config_id'))
        line_item_id = _truncate_for_log(self.kwargs.get('pk'))

        log.info(
            'LTI AGS request received: action=%s method=%s lti_config_id=%s line_item_id=%s.',
            self.action,
            request.method,
            lti_config_id,
            line_item_id,
        )

        super().initial(request, *args, **kwargs)

        # Guarded so that reading and escaping ten payload fields -- and parsing the body at
        # all, for a method DRF would not otherwise parse -- only happens when DEBUG is on.
        if log.isEnabledFor(logging.DEBUG):
            payload = request.data if request.method in ('POST', 'PUT', 'PATCH') else request.query_params

            log.debug(
                'LTI AGS request payload: action=%s method=%s lti_config_id=%s line_item_id=%s '
                'payload_keys=%s resourceId=%s resourceLinkId=%s scoreMaximum=%s userId=%s '
                'scoreGiven=%s activityProgress=%s gradingProgress=%s comment=%s timestamp=%s.',
                self.action,
                request.method,
                lti_config_id,
                line_item_id,
                _ags_payload_keys(payload),
                _ags_field_value(payload, 'resourceId'),
                _ags_field_value(payload, 'resourceLinkId'),
                _ags_field_value(payload, 'scoreMaximum'),
                _ags_field_value(payload, 'userId'),
                _ags_field_value(payload, 'scoreGiven'),
                _ags_field_value(payload, 'activityProgress'),
                _ags_field_value(payload, 'gradingProgress'),
                _ags_field_value(payload, 'comment'),
                _ags_field_value(payload, 'timestamp'),
            )

    def finalize_response(self, request, response, *args, **kwargs):
        """
        Log the outcome of every LTI AGS request (status code, and error
        keys/messages when the response is an error) so a failed tool
        integration call can be matched against what was logged in `initial`.
        """
        response = super().finalize_response(request, response, *args, **kwargs)

        is_error = response.status_code >= 400
        # Escaped for the same reason as in `initial`: these are the URL kwargs, and `pk` can
        # carry a decoded newline. An error response is logged at WARNING, so an unescaped one
        # would forge a line at the level least likely to be filtered out.
        lti_config_id = _truncate_for_log(self.kwargs.get('lti_config_id'))
        line_item_id = _truncate_for_log(self.kwargs.get('pk'))

        # Errors are the actionable case -- a tool integration that is failing -- so they are
        # logged at WARNING, where they survive a deployment that filters INFO away.
        log_at = log.warning if is_error else log.info
        log_at(
            'LTI AGS response returned: action=%s method=%s lti_config_id=%s line_item_id=%s '
            'status_code=%s error=%s.',
            getattr(self, 'action', None),
            request.method,
            lti_config_id,
            line_item_id,
            response.status_code,
            _summarize_ags_error(response.data) if is_error else None,
        )

        return response

    def get_queryset(self):
        lti_configuration = self.request.lti_configuration

        # Return all LineItems related to the LTI configuration.
        # TODO:
        # Note that each configuration currently maps 1:1
        # to each resource link (block), and this filter needs
        # improved once we start reusing LTI configurations.
        return LtiAgsLineItem.objects.filter(
            lti_configuration=lti_configuration
        )

    def perform_create(self, serializer):
        lti_configuration = self.request.lti_configuration
        serializer.save(lti_configuration=lti_configuration)

    @action(
        detail=True,
        methods=['GET'],
        url_path=r'results(?:/(?P<user_id>[^/.]+))?/?',
        renderer_classes=[LineItemResultsRenderer],
        content_negotiation_class=IgnoreContentNegotiation,
    )
    def results(self, request, user_id=None, **kwargs):
        """
        Return a Result list for an LtiAgsLineItem

        URL Parameters:
          * user_id (string): String external user id representation.

        Query Parameters:
          * limit (integer): The maximum number of records to return. Records are
                sorted with most recent timestamp first

        Returns:
          * An array of Result records, formatted by LtiAgsResultSerializer
                and returned with the media-type for LineItemResultsRenderer
        """
        line_item = self.get_object()
        scores = line_item.scores.filter(score_given__isnull=False).order_by('-timestamp')

        if user_id:
            scores = scores.filter(user_id=user_id)

        if request.query_params.get('limit'):
            scores = scores[:int(request.query_params.get('limit'))]

        serializer = LtiAgsResultSerializer(
            list(scores),
            context={'request': self.request},
            many=True,
        )

        return Response(serializer.data)

    @action(
        detail=True,
        methods=['POST'],
        parser_classes=[LineItemScoreParser],
        renderer_classes=[LineItemScoreRenderer],
        content_negotiation_class=IgnoreContentNegotiation,
    )
    def scores(self, request, *args, **kwargs):
        """
        Create a Score record for an LtiAgsLineItem

        Data:
          * A JSON object capable of being serialized by LtiAgsScoreSerializer

        Returns:
          * An copy of the saved record, formatted by LtiAgsScoreSerializer
                and returned with the media-type for LineItemScoreRenderer
        """
        line_item = self.get_object()

        user_id = request.data.get('userId')

        # Using `filter` and `first` so that when a score does not exist,
        # `existing_score` is set to `None`. Using `get` will raise `DoesNotExist`
        existing_score = line_item.scores.filter(user_id=user_id).first()

        serializer = LtiAgsScoreSerializer(
            instance=existing_score,
            data=request.data,
            context={'request': self.request},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save(line_item=line_item)
        headers = self.get_success_headers(serializer.data)
        return Response(
            serializer.data,
            status=status.HTTP_201_CREATED,
            headers=headers
        )


class LtiNrpsContextMembershipViewSet(viewsets.ReadOnlyModelViewSet):
    """
    LTI NRPS Context Membership Service endpoint.

    See full documentation at:
    http://imsglobal.org/spec/lti-nrps/v2p0
    """

    # Custom permission classes for LTI APIs
    authentication_classes = [Lti1p3ApiAuthentication]
    permission_classes = [LtiNrpsContextMembershipsPermissions]

    # Renderer classes to accept LTI NRPS content types
    renderer_classes = [
        MembershipResultRenderer,
    ]

    def attach_external_user_ids(self, data):
        """
        Preprocess the output of `get_membership` method amd appends external ids to each user.
        """

        # batch get or create external ids for all users
        user_ids = data.keys()
        users = get_user_model().objects.prefetch_related('profile').filter(id__in=user_ids)

        # get external ids
        external_ids = compat.batch_get_or_create_externalids(users)

        for userid in user_ids:
            # append external ids to user
            data[userid]['external_id'] = external_ids[userid].external_user_id

    def get_serializer_class(self):
        """
        Overrides ModelViewSet's `get_serializer_class` method.
        Checks if PII fields can be exposed and returns appropiate serializer.
        """
        if (not compat.nrps_pii_disallowed() and
                get_lti_pii_sharing_state_for_course(self.request.lti_configuration.location.course_key)):
            return LtiNrpsContextMembershipPIISerializer
        else:
            return LtiNrpsContextMembershipBasicSerializer

    def list(self, *args, **kwargs):
        """
        Overrides default list method of ModelViewSet. Calls LMS `get_course_members`
        API and returns result.

        Supports manual pagination via ``limit`` and ``page`` query parameters
        (per NRPS 2.0 §2.4.2):

        * limit (positive integer): Maximum members per page.  When absent,
          all members are returned and no pagination Link header is emitted.
        * page (positive integer, default 1): 1-indexed page number.
          Only consulted when ``limit`` is present and valid.

        When ``limit`` is present and more members remain after the current
        page, a ``Link`` header with ``rel="next"`` is included whose URL
        carries the same ``limit`` and an incremented ``page``.
        """

        # get course key
        course_key = self.request.lti_configuration.location.course_key

        try:
            data = compat.get_course_members(course_key)
            # The course-members API reports course roles only, so platform-wide staff has to
            # be resolved separately or an instance admin looks like an ordinary course admin.
            compat.merge_global_staff_roles(data)
            compat.merge_course_forum_roles(course_key, data)
            self.attach_external_user_ids(data)

            # The LMS combines unordered enrollment and role-only querysets, so
            # dict insertion order can change between paginated requests.
            members = sorted(data.values(), key=lambda m: m['id'])
            total_count = len(members)

            limit_param = self.request.query_params.get('limit')
            has_next = False
            page = 1

            if limit_param is not None:
                limit = _parse_positive_int(limit_param, default=None)
                if limit is not None:
                    page = _parse_positive_int(
                        self.request.query_params.get('page'),
                        default=1,
                    )
                    start = (page - 1) * limit
                    end = start + limit
                    members = members[start:end]
                    has_next = end < total_count

            # build correct format for the serializer
            result = {
                'id': self.request.build_absolute_uri(),
                'context': {
                    'id': course_key
                },
                'members': members,
            }

            # Serialize and return data NRPS reponse.
            serializer = self.get_serializer_class()(result)
            response = Response(serializer.data)

            if has_next:
                next_url = _build_url_with_query(self.request, {
                    'limit': limit,
                    'page': page + 1,
                })
                response['Link'] = _format_link_header(next_url, 'next')

            return response

        except LtiError as ex:
            log.warning("LTI NRPS Error: %s", ex)
            return Response({
                "error": "above_response_limit",
                "explanation": "The number of retrieved users is bigger than the maximum allowed in the configuration.",
            }, status=HTTP_403_FORBIDDEN)


@csrf_exempt
@xframe_options_exempt
@require_http_methods(['POST'])
def start_proctoring_assessment_endpoint(request):
    """
    Receives the Proctoring Tool's message to start the assessment. Emits a signal informing interested parties that
    the assessment should be started.

    Form Parameters:
    * JWT (REQUIRED): a signed JWT containing the LTI message
    """
    # In order to get the cached data (session_data and launch_data) from the cache, we need data from the JWT
    # before it has been decoded and validated using the ToolKeyHandler. Grab the data we need and validate the JWT
    # after.
    token = request.POST.get('JWT')

    try:
        decoded_jwt = jwt.decode(token, options={'verify_signature': False})
    except Exception:  # pylint: disable=broad-except
        return render(request, 'html/lti_proctoring_start_error.html', status=HTTP_400_BAD_REQUEST)

    iss = decoded_jwt.get('iss')
    resource_link_id = decoded_jwt.get('https://purl.imsglobal.org/spec/lti/claim/resource_link', {}).get('id')

    try:
        lti_config = LtiConfiguration.objects.get(
            lti_1p3_passport__lti_1p3_client_id=iss,
            location=resource_link_id
        )
    except LtiConfiguration.DoesNotExist:
        log.error(
            "Invalid resource_link id '%s' for LTI 1.3 Proctoring Services start_proctoring_assessment_endpoint",
            resource_link_id,
        )
        return render(request, 'html/lti_proctoring_start_error.html', status=HTTP_404_NOT_FOUND)

    lti_consumer = lti_config.get_lti_consumer()

    if not isinstance(lti_consumer, LtiProctoringConsumer):
        log.info("Proctoring Services for LTIConfiguration with config_id %s are not enabled", lti_config.config_id)
        return render(request, 'html/lti_proctoring_start_error.html', status=HTTP_400_BAD_REQUEST)

    # Grab the data we need from the cache: launch_data and session_data.
    common_cache_key_arguments = {
        "app": "lti",
        "user_id": request.user.id,
        "resource_link_id": resource_link_id,
    }

    launch_data_key = get_cache_key(**common_cache_key_arguments, key="launch_data")
    launch_data = get_data_from_cache(launch_data_key)
    if not launch_data:
        log.warning(
            f'There was a cache miss trying to fetch the launch data during an LTI 1.3 proctoring StartAssessment '
            f'launch when using the cache key {launch_data_key}. The LtiConfiguration config_id is '
            f'{lti_config.config_id} the user_id is {request.user.id}.'
        )
        return render(request, 'html/lti_proctoring_start_error.html', status=HTTP_400_BAD_REQUEST)

    session_data_key = get_cache_key(**common_cache_key_arguments, key="session_data")
    session_data = get_data_from_cache(session_data_key)

    lti_consumer.set_proctoring_data(
        attempt_number=launch_data.proctoring_launch_data.attempt_number,
        session_data=session_data,
        resource_link_id=launch_data.resource_link_id,
    )

    try:
        proctoring_response = lti_consumer.check_and_decode_token(token)

    except (BadJwtSignature, InvalidClaimValue, MalformedJwtToken,
            MissingRequiredClaim, NoSuitableKeys, TokenSignatureExpired):
        return render(request, 'html/lti_proctoring_start_error.html', status=HTTP_400_BAD_REQUEST)

    # If the Proctoring Tool specifies the end_assessment_return claim in its LTI launch request,
    # the Assessment Platform MUST send an End Assessment Message at the end of the user's
    # proctored exam.
    end_assessment_return = proctoring_response.get('end_assessment_return')
    if end_assessment_return:
        end_assessment_return_key = get_cache_key(**common_cache_key_arguments, key="end_assessment_return")
        # We convert the boolean to an int because memcached will return an int even if a boolean is stored. This
        # ensures a consistent return value. This assumes end_assessment_return is a boolean or can otherwise be case to
        # an integer.
        try:
            end_assessment_return_value = int(end_assessment_return)
        except ValueError:
            # If the end_assessment_return is not a boolean and cannot be cast to an integer, then assume that the value
            # is False. We do not want to return a 404 at the end of a proctored session on account of an invalid value
            # for this optional claim.
            log.error(
                "An error occurred during the handling of an LtiStartAssessment LTI lauch message for LTIConfiguration "
                f"with config_id {lti_config.config_id} and resource_link_id {resource_link_id}. The "
                "end_assessment_return Tool JWT claim is not a boolean value. An LtiEndAssessment LTI launch message "
                "will not be sent as part of the end assessment workflow."
            )
        else:
            # Set a long enough timeout to ensure learners can complete their assessments without a cache timeout.
            timeout = 60 * 60 * 12
            TieredCache.set_all_tiers(
                end_assessment_return_key,
                end_assessment_return_value,
                django_cache_timeout=timeout
            )

    LTI_1P3_PROCTORING_ASSESSMENT_STARTED.send(
        sender=None,
        attempt_number=proctoring_response["attempt_number"],
        resource_link=proctoring_response["resource_link"],
        user_id=request.user.id,
    )

    context_url = "/".join([settings.LEARNING_MICROFRONTEND_URL, "course",
                            launch_data.context_id,
                            launch_data.context_label])
    context = {}
    context.update({
        "context_url": context_url,
    })

    return render(request, 'html/lti_start_assessment.html', context, status=HTTP_200_OK)
