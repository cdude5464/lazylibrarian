"""Read-only identity diagnostics never grant alias ownership."""
import logging
from unittest import TestCase
from unittest.mock import Mock, patch, call

import requests
from lazylibrarian import qbittorrent as q, resultlist, downloadmethods as dm
from lazylibrarian.box_helper_handoff import IDENTITY_LIMITATION_PREFIX

V1 = '6' * 40
CANONICAL = '7' * 40
ALIAS = {'hash': CANONICAL, 'infohash_v1': V1, 'infohash_v2': CANONICAL + '8' * 24,
         'added_on': 1796230706, 'category': 'books'}


class IdentityLimitationTest(TestCase):
    def setUp(self):
        self.owner = patch.object(q, 'helper_owns_qbittorrent_lifecycle', return_value=True)
        self.owner.start()
        self.addCleanup(self.owner.stop)
        self.validation = patch.object(q, 'validate_box_helper_handoff_config')
        self.validation.start()
        self.addCleanup(self.validation.stop)
        self.client = Mock()
        self.client.torrents.return_value = [dict(ALIAS)]

    def test_unique_alias_is_read_only_and_reports_generation(self):
        reason = q.helper_add_preflight(self.client, V1)
        self.assertTrue(reason.startswith(IDENTITY_LIMITATION_PREFIX))
        self.assertIn('expected=' + V1, reason)
        self.assertIn('canonical=' + CANONICAL, reason)
        self.assertIn('added_on=1796230706', reason)
        self.assertEqual(self.client.mock_calls, [call.torrents()])

    def test_ordinary_v1_absent_can_proceed_and_preexisting_stays_refused(self):
        self.client.torrents.return_value = [{'hash': 'a' * 40, 'infohash_v1': None}]
        self.assertEqual(q.helper_add_preflight(self.client, V1), '')
        self.client.torrents.return_value = [{'hash': V1}]
        self.assertIn('pre-existing', q.helper_add_preflight(self.client, V1))

    def test_full_snapshot_detects_duplicate_aliases_in_any_category(self):
        self.client.torrents.return_value = [dict(ALIAS), {'hash': V1, 'category': 'arr'}]
        self.assertIn('ambiguous', q.helper_add_preflight(self.client, V1))
        self.client.torrents.assert_called_once_with()

    def test_incomplete_snapshot_and_invalid_canonical_hash_fail_closed(self):
        for snapshot in (None, {}, [None], [{}], [{'hash': 0}], [{'hash': 'not a hash'}],
                         [{'hash': None, 'infohash_v1': V1}]):
            with self.subTest(snapshot=snapshot):
                self.client.torrents.return_value = snapshot
                self.assertIn('incomplete', q.helper_add_preflight(self.client, V1))

    def test_unrelated_invalid_alias_fields_do_not_block_complete_snapshot(self):
        self.client.torrents.return_value = [{'hash': 'a' * 40, 'infohash_v1': 0, 'infohash_v2': None}]
        self.assertEqual(q.helper_add_preflight(self.client, V1), '')

    def test_api_errors_are_sanitized_without_add(self):
        for exc in (requests.HTTPError('https://secret.invalid?token=private'), TimeoutError('private')):
            self.client.torrents.side_effect = exc
            reason = q.helper_add_preflight(self.client, V1)
            self.assertIn(type(exc).__name__, reason)
            self.assertNotIn('private', reason)
            self.client.download_from_link.assert_not_called()

    def test_diagnostic_never_echoes_untrusted_metadata(self):
        for generation in (0, -1, True, float('nan'), float('inf'), 'https://secret.invalid', '<script>'):
            reason = q.identity_limitation(V1, {'hash': '<script>', 'added_on': generation,
                                             'name': 'secret', 'trackers': 'private'})
            self.assertNotIn('canonical=', reason)
            self.assertNotIn('added_on=', reason)
            self.assertNotIn('secret', reason)
            self.assertNotIn('<script>', reason)

    def test_post_add_mismatch_remains_failed_without_policy_mutation(self):
        result = q.wait_for_torrent(self.client, logging.getLogger(__name__), V1,
                                   {'success_count': 1, 'added_torrent_ids': [CANONICAL]}, 'add_torrent')
        self.assertFalse(result[0])
        self.assertTrue(result[1].startswith(IDENTITY_LIMITATION_PREFIX))
        self.client.pause.assert_not_called()
        self.client.set_share_limits.assert_not_called()

    def test_verify_provider_mismatch_never_repairs_limits(self):
        with patch.object(q, 'repair_provider_share_limits') as repair:
            result = q.verify_provider_add_result(self.client, (CANONICAL, '', False), {}, V1)
        self.assertFalse(result[0])
        self.assertIn('canonical=' + CANONICAL, result[1])
        repair.assert_not_called()

    def test_non_helper_preflight_unchanged(self):
        with patch.object(q, 'helper_owns_qbittorrent_lifecycle', return_value=False):
            self.assertEqual(q.helper_add_preflight(self.client, V1), '')
        self.client.torrents.assert_not_called()

    def test_identity_limitation_is_not_retryable_for_any_media(self):
        row = {'Status': 'Failed', 'NZBprov': 'annas', 'DLResult': q.identity_limitation(V1),
               'Source': 'direct', 'NZBmode': 'direct'}
        for media in ('AudioBook', 'eBook'):
            self.assertFalse(resultlist._failed_source_retryable(row, media))

    def test_rotating_url_and_title_alias_refusal_precedes_intent_and_add(self):
        from unittests.test_downloadmethods import FakeConfig
        for title, url in [('Original', 'magnet:?xt=urn:btih:' + V1),
                           ('Changed', 'magnet:?dn=rotated&xt=urn:btih:' + V1)]:
            with (patch.object(dm, 'CONFIG', FakeConfig()),
                  patch.object(dm, 'torrent_provider_options', return_value={'seed_ratio': 1}),
                  patch.object(q, 'get_client', return_value=self.client),
                  patch.object(dm, 'emit_box_helper_spool') as spool):
                ok, reason = dm.tor_dl_method('1', title, url, 'AudioBook', provider='provider')
            self.assertFalse(ok)
            self.assertTrue(reason.startswith(IDENTITY_LIMITATION_PREFIX))
            spool.assert_not_called()
            self.client.download_from_link.assert_not_called()

    def test_post_add_reason_persists_and_never_falls_back_to_other_client(self):
        from unittests.test_downloadmethods import FakeConfig
        reason = q.identity_limitation(V1, torrent=ALIAS)
        db = Mock()
        db.match.return_value = None
        match = [0, {'BookID': '1', 'NZBtitle': 'Vibe', 'AuxInfo': 'AudioBook',
                     'NZBmode': 'magnet', 'NZBprov': 'provider'},
                 {'NZBurl': 'magnet:?xt=urn:btih:' + V1}]
        config = FakeConfig(TOR_DOWNLOADER_TRANSMISSION=True, TRANSMISSION_HOST='unused')
        with (patch.object(dm, 'CONFIG', config),
              patch.object(dm, 'torrent_provider_options', return_value={'seed_ratio': 1}),
              patch.object(q, 'get_client', return_value=self.client),
              patch.object(q, 'helper_add_preflight', return_value=''),
              patch.object(q, 'add_torrent', return_value=(False, reason, False)),
              patch.object(dm, 'emit_box_helper_spool') as spool,
              patch.object(dm.transmission, 'add_torrent') as other_add,
              patch.object(resultlist.database, 'DBConnection', return_value=db)):
            result = resultlist.download_result(match, {'authorName': 'Adam Grant', 'bookName': 'Vibe'})
        self.assertEqual(result, 0)
        self.assertEqual(db.action.call_args.args[1][0], reason)
        self.assertEqual(spool.call_count, 1)
        self.assertEqual(spool.call_args.args[-1], 'intent')
        other_add.assert_not_called()

    def test_invalid_expected_identity_cannot_authorize_add(self):
        for expected in (None, '', 0, True, 'not-a-hash'):
            with self.subTest(expected=expected):
                self.assertIn('invalid expected', q.helper_add_preflight(self.client, expected))
        self.client.torrents.assert_not_called()

    def test_ordinary_v1_add_still_uses_exact_id_and_provider_readback(self):
        self.client.torrents.return_value = []
        self.client.download_from_link.return_value = {'success_count': 1, 'added_torrent_ids': [V1]}
        self.client.get_torrent.return_value = {'hash': V1}
        with (patch.object(q, 'get_client', return_value=self.client),
              patch.object(q, 'get_args', return_value={'ratioLimit': 1}),
              patch.object(q, 'pause_torrent') as pause,
              patch.object(q, 'repair_provider_share_limits', return_value='') as limits,
              patch.object(q.time, 'sleep')):
            result = q.add_torrent('magnet:?xt=urn:btih:' + V1, V1, {'seed_ratio': 1})
        self.assertEqual(result, (V1, '', False))
        self.client.download_from_link.assert_called_once()
        limits.assert_called_once_with(self.client, V1, {'seed_ratio': 1})
        pause.assert_called_once()
