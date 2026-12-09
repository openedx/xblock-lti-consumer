"""
lti_consumer Django application initialization.
"""

from django.apps import AppConfig


class LTIConsumerApp(AppConfig):
    """
    Configuration for the lti_consumer Django application.
    """

    name = 'lti_consumer'

    # LMS urls for LTI endpoints, CMS urls for reusable configuration management.
    # Urls are under /api/lti_consumer/
    plugin_app = {
        'url_config': {
            'lms.djangoapp': {
                'namespace': 'lti_consumer',
                'regex': '^api/',
                'relative_path': 'plugin.urls',
            },
            'cms.djangoapp': {
                'namespace': 'lti_consumer',
                'regex': '^api/',
                'relative_path': 'plugin.reusable_urls',
            },
        }
    }

    def ready(self):
        # pylint: disable=unused-import,import-outside-toplevel
        from lti_consumer.signals import signals  # noqa: F401
        from lti_consumer.authz import register_integration

        register_integration()
