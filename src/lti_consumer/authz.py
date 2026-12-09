"""Optional Open edX AuthZ integration for reusable LTI configurations."""

from __future__ import annotations

from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import CourseKey

from lti_consumer.models import ReusableLtiConfiguration

LTI_CONFIG_RESOURCE_TYPE = "lti-config"
LTI_CONFIG_MANAGE_ACTION = "lti_config.manage_config"
LTI_CONFIG_MANAGE_ACTION_KEY = f"act^{LTI_CONFIG_MANAGE_ACTION}"
COURSE_CONTENT_ACTION_KEY = "act^courses.edit_course_content"
MANAGEMENT_PARENT = "management_parent"


def _load_authz_api():
    """Return the optional AuthZ API, or ``None`` when AuthZ is not installed."""
    try:
        from openedx_authz.api.resources import (  # pylint: disable=import-outside-toplevel
            ResourceRef,
            ResourceScopeRelation,
            is_resource_allowed,
            register_resource_relationship_resolver,
            resource_relationship_registry,
        )
        from openedx_authz.api.users import is_user_allowed  # pylint: disable=import-outside-toplevel
    except ModuleNotFoundError as exc:
        if exc.name != "openedx_authz":
            raise
        return None
    return {
        "ResourceRef": ResourceRef,
        "ResourceScopeRelation": ResourceScopeRelation,
        "is_resource_allowed": is_resource_allowed,
        "is_user_allowed": is_user_allowed,
        "register_resource_relationship_resolver": register_resource_relationship_resolver,
        "resource_relationship_registry": resource_relationship_registry,
    }


def is_available() -> bool:
    """Return whether the optional AuthZ integration can be used."""
    return _load_authz_api() is not None


class ReusableLtiConfigurationResolver:
    """Resolve reusable LTI configurations to their management scopes."""

    def get_scopes(self, resource, relationship):
        """Return management-parent relations for one persisted configuration."""
        if relationship != MANAGEMENT_PARENT:
            return ()

        try:
            configuration = ReusableLtiConfiguration.objects.get(passport_id=resource.resource_id)
        except ReusableLtiConfiguration.DoesNotExist:
            return ()

        if configuration.context_type == "course":
            try:
                course_key = CourseKey.from_string(configuration.context_key)
            except (InvalidKeyError, TypeError, ValueError):
                return ()
            parent_scopes = (
                configuration.context_key,
                f"lti-config:{course_key.org}:*",
            )
        elif configuration.context_type == "organization":
            parent_scopes = (f"lti-config:{configuration.context_key}:*",)
        elif configuration.context_type == "site":
            parent_scopes = ("lti-config:*",)
        else:
            return ()

        authz = _load_authz_api()
        if authz is None:
            return ()
        relation = authz["ResourceScopeRelation"]
        return tuple(
            relation(MANAGEMENT_PARENT, scope_external_key)
            for scope_external_key in parent_scopes
        )


def register_integration() -> bool:
    """Register the reusable-LTI resolver and action mappings with AuthZ."""
    authz = _load_authz_api()
    if authz is None:
        return False

    authz["register_resource_relationship_resolver"](
        LTI_CONFIG_RESOURCE_TYPE,
        ReusableLtiConfigurationResolver(),
    )
    registry = authz["resource_relationship_registry"]
    registry.register_action_mapping(
        LTI_CONFIG_RESOURCE_TYPE,
        LTI_CONFIG_MANAGE_ACTION_KEY,
        COURSE_CONTENT_ACTION_KEY,
    )
    registry.register_action_mapping(
        LTI_CONFIG_RESOURCE_TYPE,
        LTI_CONFIG_MANAGE_ACTION_KEY,
        LTI_CONFIG_MANAGE_ACTION_KEY,
    )
    return True


def _username(actor) -> str:
    """Return the actor identifier used by AuthZ."""
    return str(getattr(actor, "username", "") or "")


def can_manage_configuration(actor, configuration):
    """Return an AuthZ decision for a persisted configuration.

    ``None`` means AuthZ is unavailable and lets the caller use its legacy
    platform compatibility checks.
    """
    authz = _load_authz_api()
    if authz is None:
        return None
    resource_id = getattr(configuration, "passport_id", None)
    if resource_id is None:
        return None

    resource = authz["ResourceRef"](
        LTI_CONFIG_RESOURCE_TYPE,
        str(resource_id),
    )
    return authz["is_resource_allowed"](
        _username(actor),
        LTI_CONFIG_MANAGE_ACTION,
        resource,
    )


def can_manage_context(actor, context_type, context_key):
    """Return whether AuthZ allows management of a prospective context."""
    authz = _load_authz_api()
    if authz is None:
        return None

    if context_type == "course":
        course_key = CourseKey.from_string(context_key)
        parent_scopes = (
            context_key,
            f"lti-config:{course_key.org}:*",
        )
    elif context_type == "organization":
        parent_scopes = (f"lti-config:{context_key}:*",)
    elif context_type == "site":
        parent_scopes = ("lti-config:*",)
    else:
        return False

    checks = [(LTI_CONFIG_MANAGE_ACTION, scope) for scope in parent_scopes]
    if context_type == "course":
        checks.append(("courses.edit_course_content", context_key))
    return any(
        authz["is_user_allowed"](_username(actor), action, scope)
        for action, scope in checks
    )


__all__ = [
    "LTI_CONFIG_MANAGE_ACTION",
    "LTI_CONFIG_MANAGE_ACTION_KEY",
    "LTI_CONFIG_RESOURCE_TYPE",
    "ReusableLtiConfigurationResolver",
    "can_manage_configuration",
    "can_manage_context",
    "is_available",
    "register_integration",
]
