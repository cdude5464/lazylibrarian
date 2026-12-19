"""Google Books requests retain credentials without disclosing them in diagnostics."""
import queue
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, quote, urlsplit

from requests.exceptions import RequestException
from lazylibrarian import gb, importer


class GoogleBooksSecretLoggingTest(unittest.TestCase):
    def setUp(self):
        self.secret = 'FABRICATED-secret+/never-log'
        self.private_path = 'FABRICATED-private-endpoint'
        self.config = {'GB_URL': 'https://metadata.invalid/' + self.private_path,
                       'GB_API': self.secret, 'IMP_PREFLANG': 'en'}
        self.logger = Mock()
        self.error = RequestException('request failed https://metadata.invalid/' + self.private_path
                                      + '?ApIkEy=' + quote(self.secret, safe='') + '&token=' + self.secret)

    def client(self):
        with patch.object(gb, 'CONFIG', self.config):
            client = gb.GoogleBooks()
        client.logger = self.logger
        return client

    def assert_safe(self):
        text = str(self.logger.mock_calls)
        for value in (self.secret, quote(self.secret, safe=''), self.private_path,
                      'https://', 'ApIkEy=', 'token=', 'Traceback'):
            self.assertNotIn(value, text)

    def assert_request(self, request):
        for call in request.call_args_list:
            url = urlsplit(call.args[0])
            self.assertEqual(url.scheme, 'https')
            self.assertEqual(url.netloc, 'metadata.invalid')
            self.assertTrue(url.path.startswith('/' + self.private_path + '/books/v1/volumes'))
            self.assertEqual(parse_qs(url.query)['key'], [self.secret])

    def test_success_retains_request_and_queue_for_cached_and_fresh_responses(self):
        for cached in (False, True):
            with self.subTest(cached=cached):
                client = self.client(); result = queue.Queue()
                with patch.object(gb.BLOCKHANDLER, 'is_blocked', return_value=False), \
                     patch.object(gb, 'json_request', return_value=({'totalItems': 1, 'items': []}, cached)) as request:
                    client.find_results('Test Title', result)
                self.assertEqual(result.get_nowait(), [])
                self.assertEqual(request.call_count, 2)
                self.assert_request(request)
                self.assertEqual(client.params['key'], self.secret)
                self.assert_safe()

    def test_search_request_exception_preserves_empty_result_and_omits_error_text(self):
        client = self.client(); result = queue.Queue()
        with patch.object(gb.BLOCKHANDLER, 'is_blocked', return_value=False), \
             patch.object(gb, 'json_request', side_effect=self.error) as request:
            client.find_results('Test Title', result)
        self.assertEqual(request.call_count, 2)
        self.assert_request(request)
        self.assertEqual(result.get_nowait(), [])
        self.assertIn('RequestException', str(self.logger.warning.call_args_list))
        self.assert_safe()

    def test_outer_search_exception_preserves_return_without_traceback_text(self):
        client = self.client(); result = Mock(); result.put.side_effect = self.error
        with patch.object(gb.BLOCKHANDLER, 'is_blocked', return_value=False), \
             patch.object(gb, 'json_request', return_value=(None, False)):
            self.assertIsNone(client.find_results('Test Title', result))
        self.assertIn('RequestException', str(self.logger.error.call_args_list))
        self.assert_safe()

    def test_author_request_and_outer_exceptions_keep_database_cleanup(self):
        for outer in (False, True):
            with self.subTest(outer=outer):
                client = self.client(); db = Mock(); db.match.return_value = None
                with patch.object(gb, 'CONFIG', self.config), \
                     patch.object(gb.BLOCKHANDLER, 'is_blocked', return_value=False), \
                     patch.object(gb.database, 'DBConnection', return_value=db), \
                     patch.object(gb, 'json_request', side_effect=self.error) as request, \
                     patch.object(gb, 'delete_empty_series', side_effect=self.error if outer else None), \
                     patch.object(importer, 'update_totals'):
                    self.assertIsNone(client.get_author_books('author-id', 'Test Author', refresh=True))
                self.assert_request(request)
                request.assert_called_once()
                self.assertEqual(request.call_args.kwargs, {'use_cache': False})
                db.close.assert_called_once_with()
                self.assert_safe()

    def test_single_book_request_exception_still_propagates_unchanged(self):
        client = self.client()
        with patch.object(gb, 'CONFIG', self.config), \
             patch.object(gb.BLOCKHANDLER, 'is_blocked', return_value=False), \
             patch.object(gb, 'json_request', side_effect=self.error) as request:
            with self.assertRaises(RequestException) as raised:
                client.add_bookid_to_db('test-book')
        self.assertIs(raised.exception, self.error)
        # The existing single-book path interpolates the key directly. Preserve
        # that exact URL, including literal '+'; do not impose search encoding.
        request.assert_called_once_with(
            self.config['GB_URL'] + '/books/v1/volumes/test-book?key=' + self.secret)
        self.assert_safe()
