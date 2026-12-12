"""The log data endpoint must enforce the log page's actual user permissions."""
from contextlib import contextmanager
from http.cookies import SimpleCookie
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import cherrypy
import lazylibrarian
from lazylibrarian import webServe


class FakeConfig(dict):
    def __init__(self, **values):
        super().__init__(**values)
        self.writes = []

    def get_bool(self, key):
        return bool(self.get(key))

    def get_str(self, key):
        return self.get(key, '')

    def set_int(self, key, value):
        self.writes.append((key, value))
        self[key] = value

    def set_bool(self, key, value):
        self.writes.append((key, value))
        self[key] = value


class GetLogPermissionsTest(unittest.TestCase):
    @contextmanager
    def request(self, permissions, *, registered=True, proxy=True, cookie=False, accounts=True):
        config = FakeConfig(USER_ACCOUNTS=accounts, PROXY_AUTH=proxy,
                            PROXY_AUTH_USER='X-Forwarded-User', HTTP_ROOT='/books', DETAILEDUILOG=False)
        request = SimpleNamespace(cookie=SimpleCookie(),
                                  headers={'X-Forwarded-User': 'registered@example.invalid'} if proxy else {},
                                  request_line='GET /books/get_log HTTP/1.1')
        response = SimpleNamespace(cookie=SimpleCookie())
        if cookie:
            request.cookie['ll_uid'] = 'user42'
        row = {'UserID': 'user42', 'Perms': permissions} if registered else None
        db = Mock()
        db.match.side_effect = lambda sql, params: row if params[0] in {
            'user42', 'registered@example.invalid'} else None
        rows = [[1, 'INFO', 'older fabricated log'], [2, 'WARNING', 'newer fabricated log']]
        with (patch.object(webServe, 'CONFIG', config),
              patch.object(webServe.database, 'DBConnection', return_value=db),
              patch.object(cherrypy, 'request', request),
              patch.object(cherrypy, 'response', response),
              patch.object(webServe.TELEMETRY, 'record_usage_data'),
              patch.object(webServe.LOGCONFIG, 'get_ui_logrows', return_value=(rows, 2)) as reader):
            yield SimpleNamespace(config=config, request=request, response=response, db=db,
                                  reader=reader, rows=rows, interface=webServe.WebInterface())

    def test_registered_proxy_viewer_cannot_read_logs_or_change_display_settings(self):
        with self.request(lazylibrarian.perm_ebook) as context:
            with self.assertRaises(cherrypy.HTTPError) as denied:
                context.interface.get_log(iDisplayLength=500)
            self.assertEqual(403, denied.exception.status)
            context.reader.assert_not_called()
            self.assertNotIn('DISPLAYLENGTH', context.config)
            self.assertEqual('user42', context.request.cookie['ll_uid'].value)

    def test_log_permission_allows_proxy_first_request_and_keeps_filter_sort_page(self):
        with self.request(lazylibrarian.perm_logs) as context:
            result = context.interface.get_log(iDisplayLength=1, sSearch='fabricated', level='WARNING')
            self.assertEqual({'iTotalDisplayRecords': 2, 'iTotalRecords': 2,
                              'aaData': [[2, 'WARNING', 'newer fabricated log']]}, result)
            context.reader.assert_called_once_with('fabricated', 30)
            self.assertEqual(1, context.config['DISPLAYLENGTH'])
            self.assertEqual('user42', context.response.cookie['ll_uid'].value)

    def test_registered_cookie_user_with_log_permission_still_reads_logs(self):
        with self.request(lazylibrarian.perm_logs, proxy=False, cookie=True) as context:
            result = context.interface.get_log()
            self.assertEqual(2, len(result['aaData']))
            context.reader.assert_called_once()

    def test_registered_cookie_viewer_without_log_permission_is_denied(self):
        with self.request(lazylibrarian.perm_ebook, proxy=False, cookie=True) as context:
            with self.assertRaises(cherrypy.HTTPError) as denied:
                context.interface.get_log()
            self.assertEqual(403, denied.exception.status)
            context.reader.assert_not_called()

    def test_unknown_proxy_user_is_denied_without_reading_logs(self):
        with self.request(lazylibrarian.perm_all, registered=False) as context:
            with self.assertRaises(cherrypy.HTTPError) as denied:
                context.interface.get_log()
            self.assertEqual(403, denied.exception.status)
            context.reader.assert_not_called()
            self.assertNotIn('DISPLAYLENGTH', context.config)

    def test_disabled_user_accounts_preserve_legacy_log_access(self):
        with self.request(0, accounts=False) as context:
            result = context.interface.get_log()
            self.assertEqual(2, len(result['aaData']))
            context.db.match.assert_not_called()
            context.reader.assert_called_once()

    def test_viewer_cannot_fetch_header_build_archive_or_toggle_detailed_logs(self):
        for name in ('log_header', 'get_support_zip', 'toggle_detailed_logs'):
            with self.subTest(endpoint=name), self.request(lazylibrarian.perm_ebook) as context:
                with (patch.object(webServe, 'log_header') as header,
                      patch.object(webServe, 'create_support_zip') as archive,
                      patch.object(context.interface, 'label_thread') as label,
                      patch.object(cherrypy.lib.static, 'serve_file') as serve):
                    with self.assertRaises(cherrypy.HTTPError) as denied:
                        getattr(context.interface, name)()
                    self.assertEqual(403, denied.exception.status)
                    header.assert_not_called()
                    archive.assert_not_called()
                    label.assert_not_called()
                    serve.assert_not_called()
                    self.assertEqual([], context.config.writes)
                    context.reader.assert_not_called()

    def test_log_permission_retains_header_and_support_archive_behavior(self):
        with self.request(lazylibrarian.perm_logs) as context:
            with patch.object(webServe, 'log_header', return_value='fabricated header') as header:
                self.assertEqual('fabricated header', context.interface.log_header())
                header.assert_called_once_with()
            with (patch.object(webServe, 'create_support_zip', return_value=('archive ready', '/tmp/fabricated-support.zip')) as archive,
                  patch.object(context.interface, 'label_thread') as label,
                  patch.object(cherrypy.lib.static, 'serve_file', return_value=b'fabricated zip') as serve):
                self.assertEqual(b'fabricated zip', context.interface.get_support_zip())
                archive.assert_called_once_with()
                label.assert_called_once_with('SAVELOG')
                serve.assert_called_once_with('/tmp/fabricated-support.zip', 'application/x-download',
                                              'attachment', 'fabricated-support.zip')

    def test_log_permission_retains_detailed_log_toggle_and_redirect(self):
        with self.request(lazylibrarian.perm_logs) as context:
            with patch.object(cherrypy, 'url', return_value='http://localhost/books/toggle_detailed_logs'):
                with self.assertRaises(cherrypy.HTTPRedirect) as redirect:
                    context.interface.toggle_detailed_logs()
            self.assertEqual(['http://localhost/books/logs'], redirect.exception.urls)
            self.assertEqual([('DETAILEDUILOG', True)], context.config.writes)
            self.assertTrue(context.config['DETAILEDUILOG'])
