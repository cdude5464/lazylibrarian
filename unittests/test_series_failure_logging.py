"""Series lookup failures must not disclose request credentials."""
import unittest
from unittest.mock import patch
from xml.etree import ElementTree

from lazylibrarian import bookwork


class FakeConfig(dict):
    def get_bool(self, key):
        return bool(self.get(key))


class SeriesFailureLoggingTest(unittest.TestCase):
    def setUp(self):
        self.secret = 'FABRICATED-series-query-secret-DO-NOT-LOG'
        self.config = FakeConfig(GR_URL='https://metadata.invalid/FABRICATED-url-secret', GR_API=self.secret)
        self.url = self.config['GR_URL'] + '/work/123/series?format=xml&key=' + self.secret

    def test_failed_lookup_omits_complete_url_and_query_credential(self):
        with (patch.object(bookwork, 'CONFIG', self.config),
              patch.object(bookwork, 'gr_xml_request', return_value=(None, 'error with ' + self.url)) as request,
              self.assertLogs('lazylibrarian.bookwork', level='WARNING') as logged):
            result = bookwork.get_work_series('123')
        request.assert_called_once_with(self.url)
        self.assertEqual(result, [])
        self.assertEqual(logged.output, [
            'WARNING:lazylibrarian.bookwork:Error getting XML for Goodreads work series lookup'])
        for sensitive in (self.secret, self.url, 'key=', 'https://'):
            self.assertNotIn(sensitive, '\n'.join(logged.output))

    def test_success_keeps_request_and_return_behavior_without_warning(self):
        xml = ElementTree.fromstring('<GoodreadsResponse><series_work><series><title>The Series</title><id>456</id><series_works_count>3</series_works_count></series><user_position>2</user_position></series_work></GoodreadsResponse>')
        with (patch.object(bookwork, 'CONFIG', self.config),
              patch.object(bookwork, 'gr_xml_request', return_value=(xml, '')) as request,
              patch.object(bookwork, 'ensure_series_in_db') as ensure,
              self.assertNoLogs('lazylibrarian.bookwork', level='WARNING')):
            self.assertEqual(bookwork.get_work_series('123'), [('GR456', '2', 'The Series')])
        request.assert_called_once_with(self.url)
        ensure.assert_called_once_with('GR456', 'The Series', '123', '')

    def test_request_exception_propagates_unchanged_without_new_logging(self):
        error = RuntimeError('fabricated transport failure')
        with (patch.object(bookwork, 'CONFIG', self.config),
              patch.object(bookwork, 'gr_xml_request', side_effect=error),
              self.assertNoLogs('lazylibrarian.bookwork', level='WARNING')):
            with self.assertRaises(RuntimeError) as raised:
                bookwork.get_work_series('123')
        self.assertIs(raised.exception, error)

class GoodreadsBookPageLoggingTest(unittest.TestCase):
    def test_actual_fallback_statements_keep_request_but_never_log_url(self):
        # Execute the actual narrow fallback statements, without author refresh,
        # database writes, network, or the unrelated import/matching pipeline.
        import ast
        import inspect
        import logging
        from types import SimpleNamespace
        from urllib.parse import urlencode
        from unittest.mock import Mock
        from lazylibrarian import gr

        source = inspect.getsource(gr)
        tree = ast.parse(source)
        method = next(n for n in ast.walk(tree)
                      if isinstance(n, ast.FunctionDef) and n.name == 'get_author_books')
        assignments = [n for n in ast.walk(method) if isinstance(n, ast.Assign)]
        book_urls = [n for n in assignments
                     if any(isinstance(t, ast.Name) and t.id == 'book_url' for t in n.targets)]
        request = next(n for n in assignments
                       if isinstance(n.value, ast.Call)
                       and isinstance(n.value.func, ast.Name) and n.value.func.id == 'gr_xml_request'
                       and n.value.args and isinstance(n.value.args[0], ast.Name)
                       and n.value.args[0].id == 'book_url')
        language = next(n for n in assignments
                        if any(isinstance(t, ast.Name) and t.id == 'lang_source' for t in n.targets)
                        and 'bookpage' in ast.get_source_segment(source, n))
        expressions = [n for n in ast.walk(method) if isinstance(n, ast.Expr)
                       and isinstance(n.value, ast.Call)]
        diagnostic = next(n for n in expressions
                          if any(isinstance(x, ast.Constant) and isinstance(x.value, str)
                                 and ('Book URL:' in x.value or 'Goodreads book-page XML' in x.value)
                                 for x in ast.walk(n)))
        final_log = next(n for n in expressions
                         if any(isinstance(x, ast.Name) and x.id == 'lang_source' for x in ast.walk(n)))
        for field in ('id', 'isbn'):
            with self.subTest(field=field):
                secret = 'FABRICATED-query-key-never-log'
                url_secret = 'FABRICATED-private-path'
                book = ElementTree.fromstring('<book><id>123</id><isbn>0123456789</isbn></book>')
                fetch = Mock(return_value=(ElementTree.fromstring('<book/>'), False))
                env = {'CONFIG': {'GR_URL': 'https://metadata.invalid/' + url_secret},
                       'book': book, 'find_field': field, 'urlencode': urlencode,
                       'self': SimpleNamespace(params={'key': secret}, logger=logging.getLogger('series-secret-test')),
                       'gr_xml_request': fetch, 'book_language': 'en', 'bookname': 'A Book'}
                assignment = next(n for n in book_urls
                                  if ('book/show/' in ast.get_source_segment(source, n)) == (field == 'id'))
                module = ast.Module(body=[assignment, diagnostic, request, language, final_log], type_ignores=[])
                with self.assertLogs('series-secret-test', level='DEBUG') as logged:
                    exec(compile(module, '<actual-gr-fallback>', 'exec'), env)
                fetch.assert_called_once_with(env['book_url'])
                self.assertIn(secret, env['book_url'])
                self.assertIn(url_secret, env['book_url'])
                self.assertEqual(env['lang_source'], 'bookpage')
                self.assertIn('en bookpage A Book', '\n'.join(logged.output))
                for sensitive in (secret, url_secret, env['book_url'], 'key=', 'https://'):
                    self.assertNotIn(sensitive, '\n'.join(logged.output))

class GoodreadsRequestDiagnosticsTest(unittest.TestCase):
    def config(self):
        class Config(FakeConfig):
            def get_csv(self, key): return self.get(key, '')
            def get_int(self, key): return int(self.get(key, 0))
        return Config(GR_URL='https://metadata.invalid/FABRICATED-private-path',
                      GR_API='FABRICATED-gr-request-secret')

    def test_all_search_diagnostics_are_static_operation_labels(self):
        import ast
        import inspect
        import logging
        from types import SimpleNamespace
        from lazylibrarian import gr
        tree = ast.parse(inspect.getsource(gr))
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Expr)
                 and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Attribute)
                 and n.value.func.attr == 'debug' and isinstance(n.value.func.value, ast.Attribute)
                 and n.value.func.value.attr == 'searchinglogger'
                 and n.value.args and (
                     isinstance(n.value.args[0], ast.Name) and n.value.args[0].id in {'url', 'set_url'}
                     or isinstance(n.value.args[0], ast.Constant) and isinstance(n.value.args[0].value, str)
                     and n.value.args[0].value.startswith('Goodreads '))]
        self.assertEqual(len(calls), 8)
        self.assertTrue(all(len(n.value.args) == 1 and isinstance(n.value.args[0], ast.Constant)
                            and isinstance(n.value.args[0].value, str) for n in calls))
        env = {'self': SimpleNamespace(searchinglogger=logging.getLogger('gr-static-secret-test')),
               'url': 'https://metadata.invalid/?key=FABRICATED-secret',
               'set_url': 'https://metadata.invalid/?key=FABRICATED-secret'}
        with self.assertLogs('gr-static-secret-test', level='DEBUG') as logged:
            exec(compile(ast.Module(body=calls, type_ignores=[]), '<actual-gr-request-diagnostics>', 'exec'), env)
        self.assertNotIn('FABRICATED-secret', '\n'.join(logged.output))
        self.assertNotIn('https://', '\n'.join(logged.output))

    def test_author_id_request_exception_keeps_return_without_url_or_error_text(self):
        from lazylibrarian import gr
        config = self.config()
        exception = RuntimeError('request failed with https://metadata.invalid/?key=' + config['GR_API'])
        with (patch.object(gr, 'CONFIG', config),
              patch.object(gr, 'gr_xml_request', side_effect=exception) as fetch,
              self.assertLogs(level='DEBUG') as logged):
            result = gr.GoodReads().find_author_id('Example Author')
        self.assertEqual(result, {})
        self.assertIn(config['GR_API'], fetch.call_args.args[0])
        self.assertEqual(fetch.call_args.kwargs, {'use_cache': True})
        self.assertIn('RuntimeError finding authorid', '\n'.join(logged.output))
        for secret in (config['GR_API'], 'FABRICATED-private-path', str(exception)):
            self.assertNotIn(secret, '\n'.join(logged.output))

    def test_refresh_request_exception_keeps_failed_result_without_persisting_url(self):
        from unittest.mock import Mock
        from lazylibrarian import gr
        config = self.config()
        exception = RuntimeError('request failed with https://metadata.invalid/?key=' + config['GR_API'])
        db = Mock()
        with (patch.object(gr, 'CONFIG', config),
              patch.object(gr, 'gr_xml_request', side_effect=exception) as fetch,
              patch.object(gr.database, 'DBConnection', return_value=db),
              self.assertLogs(level='DEBUG') as logged):
            result = gr.GoodReads().add_bookid_to_db('123')
        self.assertFalse(result)
        self.assertIn(config['GR_API'], fetch.call_args.args[0])
        self.assertIn('UPDATE books SET ScanResult', db.action.call_args.args[0])
        self.assertIn('RuntimeError', db.action.call_args.args[1][0])
        self.assertEqual(db.action.call_args.args[1][1], '123')
        for secret in (config['GR_API'], 'FABRICATED-private-path', str(exception)):
            self.assertNotIn(secret, '\n'.join(logged.output))
            self.assertNotIn(secret, db.action.call_args.args[1][0])
        db.close.assert_called_once()
