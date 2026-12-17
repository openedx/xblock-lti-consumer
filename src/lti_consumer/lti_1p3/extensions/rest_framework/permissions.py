"""
Django REST Framework extensions for LTI 1.3 & LTI Advantage implementation.

Implements a custom authorization classes to be used by any of the
LTI Advantage extensions.
"""
import logging

from rest_framework import permissions

log = logging.getLogger(__name__)


class LTIBasePermissions(permissions.BasePermission):
    """
    Base LTI Permissions.

    This checks if the token included in the request
    has the allowed scopes. Allowed scopes should be
    returned by ``get_permission_scopes`` method, which
    should be implemented by child classes.
    """
    def has_permission(self, request, view):
        # Retrieves token from request, which was already checked by
        # the Authentication class, so we assume it's a sane value.
        auth_token = request.headers['Authorization'].split()[1]

        scopes = self.get_permission_scopes(request, view)

        if scopes:
            return request.lti_consumer.check_token(auth_token, scopes)

        # No scope list for this action means nothing the token carries can satisfy it, so the
        # request is refused without `check_token` ever running -- and therefore without the
        # scope comparison that explains every other 403. Log it, or the denial is invisible:
        # the caller sees a bare 403 and the logs show only the status code.
        log.warning(
            'LTI 1.3 permission denied before the scope check: no scopes are defined for '
            'action=%s in %s, so the token was never compared against anything.',
            getattr(view, 'action', None),
            type(self).__name__,
        )
        return False

    def get_permission_scopes(self, request, view):
        """
        This method should be overriden by child classes to return
        a list of allowed scopes.
        """
        raise NotImplementedError


class LtiAgsPermissions(LTIBasePermissions):
    """
    LTI AGS Permissions.

    This checks if the token included in the request
    has the allowed scopes to read/write LTI AGS items
    (LineItems, Results, Score).

    LineItem scopes: https://www.imsglobal.org/spec/lti-ags/v2p0#scope-and-allowed-http-methods
    Results: Not implemented yet.
    Score: Not implemented yet.
    """

    # Actions that create, modify or remove a line item, as opposed to reading one or
    # submitting a grade against it.
    LINE_ITEM_WRITE_ACTIONS = frozenset({'create', 'update', 'partial_update', 'destroy'})

    def has_permission(self, request, view):
        """
        Check the configuration's AGS mode before checking the token scopes.

        Declarative mode means the platform owns the block's line item and the tool submits
        grades against it -- the field's own help text is "Allow tools to submit grades only".
        The `lineitem` scope is still needed there to read it and to post scores, so scope
        alone does not distinguish the two modes, and without this check a tool could create
        extra line items or modify and delete the platform's own, taking its scores with it.
        Grade submission and reads are unaffected.
        """
        lti_configuration = request.lti_configuration
        ags_mode = lti_configuration.get_lti_advantage_ags_mode()

        if ags_mode == lti_configuration.LTI_ADVANTAGE_AGS_DISABLED:
            return False

        if (
            ags_mode == lti_configuration.LTI_ADVANTAGE_AGS_DECLARATIVE and
            getattr(view, 'action', None) in self.LINE_ITEM_WRITE_ACTIONS
        ):
            return False

        return super().has_permission(request, view)

    def get_permission_scopes(self, request, view):
        """
        Return LTI AGS allowed scopes.
        """
        scopes = []
        if view.action in ['list', 'retrieve']:
            # We don't need to wrap this around a try-catch because
            # the token was already tested by the Authentication class.
            scopes = [
                'https://purl.imsglobal.org/spec/lti-ags/scope/lineitem.readonly',
                'https://purl.imsglobal.org/spec/lti-ags/scope/lineitem',
            ]
        elif view.action in ['create', 'update', 'partial_update', 'destroy']:
            scopes = [
                'https://purl.imsglobal.org/spec/lti-ags/scope/lineitem',
            ]
        elif view.action in ['results']:
            scopes = [
                'https://purl.imsglobal.org/spec/lti-ags/scope/result.readonly'
            ]
        elif view.action in ['scores']:
            scopes = [
                'https://purl.imsglobal.org/spec/lti-ags/scope/score',
            ]

        return scopes


class LtiNrpsContextMembershipsPermissions(LTIBasePermissions):
    """
    LTI NRPS Context Memberships Permissions.

    This checks if the token included in the request has the allowed scopes to read/write
    the LTI NRPS Context Memberships Service.

    Context Membership scopes: https://www.imsglobal.org/spec/lti-nrps/v2p0#scope-and-service-security
    """

    def has_permission(self, request, view):
        """
        Check that NRPS is enabled on the LTI configuration before
        checking the token scopes.
        """
        if not request.lti_configuration.get_lti_advantage_nrps_enabled():
            return False
        return super().has_permission(request, view)

    def get_permission_scopes(self, request, view):
        """
        Return LTI NRPS Context Memberships allowed scopes.
        """
        scopes = []

        if view.action == 'list':
            scopes = [
                'https://purl.imsglobal.org/spec/lti-nrps/scope/contextmembership.readonly'
            ]

        return scopes


class LtiProctoringAcsPermissions(LTIBasePermissions):
    """
    LTI ACS Permissions.

    This checks if the token included in the request
    has the allowed scopes to perform ACS actions
    (insert action examples here)

    Link to relevant docs: (ims global docs url here)
    """

    def get_permission_scopes(self, request, view):
        """
        Return the LTI ACS scope.
        There is only one: http://www.imsglobal.org/spec/proctoring/v1p0#h.ckrfa92a27mw
        """
        return [
            'https://purl.imsglobal.org/spec/lti-ap/scope/control.all',
        ]
