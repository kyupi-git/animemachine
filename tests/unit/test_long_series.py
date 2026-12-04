from __future__ import annotations

import unittest
import contextlib
import sqlite3
import tempfile
from unittest import mock
from pathlib import Path

from animemachine.catalog.episodes import parse_episode, normalize_sequence
from animemachine.integrations import catchup, playback
from animemachine.library import editions, external, layout


class LongSeriesTests(unittest.TestCase):
    def items(self,count):
        return [playback.PlaybackItem(playback.MediaLocator.remote(f'Episode {index}.mkv',f'Episode {index}.mkv','mkv',1,'test'),
                                      f'Episode {index}',float(index),1,'ani-rss') for index in range(1,count+1)]

    def test_long_episode_pages_resume_jump_and_keep_global_indexes(self):
        items=self.items(1189)
        page=playback.episode_page(items,resume=1033)
        self.assertEqual('1001',page['selectedSegment'])
        self.assertEqual(1033,page['selectedIndex'])
        self.assertEqual(100,len(page['items']))
        self.assertEqual(1001,page['items'][0]['index'])
        self.assertEqual(12,len(page['segments']))
        self.assertEqual('1101',playback.episode_page(items)['selectedSegment'])
        self.assertEqual('1',playback.episode_page(items,episode=12)['selectedSegment'])
        self.assertEqual(101,playback.episode_page(items,segment='101',resume=1033)['selectedIndex'])
        with self.assertRaisesRegex(ValueError,'invalid_episode'):
            playback.episode_page(items,episode=float('nan'))

    def test_long_handoff_reads_the_index_then_only_bounded_media(self):
        items=self.items(1189)
        with mock.patch.object(playback,'collect_items',return_value=items) as collect:
            _,queue=playback.playlist_payload(Path('/unused'),1,{},playback.MediaTokenRegistry(),
                                              'http://localhost',start=1033,source='ani-rss:test')
        self.assertEqual([float(index) for index in range(1033,1133)],[item.episode for item in queue])
        self.assertTrue(collect.call_args.kwargs['cached_only'])

    def test_large_mixed_queue_keeps_selected_range_without_statting_each_video(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = {'deployment': {'libraryUncRoot': str(root)}}
            items, owners = [], []
            for number in range(1, 1001):
                directory = root / str((number - 1) // 100)
                directory.mkdir(exist_ok=True)
                path = directory / f'Show - {number:04}.mkv'
                # Only entry files exist. Later entries deliberately exercise
                # deferred checks against stale indexed inventory.
                if number in (1, 501):
                    path.write_bytes(b'media')
                path.with_suffix('.srt').write_bytes(b'subtitle')
                items.append(playback.PlaybackItem(playback.MediaLocator.local(path, 5), path.name,
                                                    float(number), 5, 'managed'))
                owners.append(1 if number <= 500 else 2)
            groups = [{'animeId': owner, 'episodes': [], 'count': 0} for owner in (1, 2)]
            with mock.patch.object(playback, 'authorize_media_path', wraps=playback.authorize_media_path) as authorize:
                selected, identities, updated = catchup.validate(items, owners, groups, config)
            self.assertEqual(1000, len(selected))
            self.assertEqual(2, authorize.call_count)
            self.assertEqual([500, 500], [group['count'] for group in updated])
            registry = playback.MediaTokenRegistry()
            with mock.patch.object(playback.os, 'scandir', wraps=playback.os.scandir) as scans, \
                    mock.patch.object(playback, 'authorize_media_path', wraps=playback.authorize_media_path) as authorize, \
                    mock.patch.object(Path, 'is_file', side_effect=AssertionError('per-item file probe')):
                body, queue = playback.playlist_payload(root / 'unused', 0, config, registry, 'http://localhost',
                    items=selected, anime_ids=identities, force_http=True)
            self.assertEqual(1000, len(queue))
            self.assertEqual(1000, body.count(b'#EXTINF:'))
            self.assertEqual(1000, body.count(b'#EXTVLCOPT:'))
            self.assertEqual(10, scans.call_count)
            self.assertEqual(12, authorize.call_count)  # Two entries, ten directories.
            self.assertEqual((1, 1000), (queue[0].episode, queue[-1].episode))
            last_url = body.decode().splitlines()[-1]
            locator = registry.resolve(last_url.split('/media/')[1].split('/')[0])
            with self.assertRaises(playback.path_policy.PathAuthorizationError):
                with playback.open_authorized_media(locator.local_path, config):
                    self.fail('stale indexed file opened')

    def test_deferred_queue_still_rejects_outside_roots(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            media = root / 'Show.mkv'
            media.write_bytes(b'media')
            first = playback.PlaybackItem(playback.MediaLocator.local(media), 'Show', 1, 5, 'managed')
            outside = playback.PlaybackItem(playback.MediaLocator.local(root.parent / 'outside.mkv'), 'Other', 2, 1, 'managed')
            config = {'deployment': {'libraryUncRoot': str(root)}}
            with self.assertRaisesRegex(playback.path_policy.PathAuthorizationError, 'outside configured'):
                playback.playlist_payload(root / 'unused', 0, config, playback.MediaTokenRegistry(),
                    'http://localhost', items=[first] * 101 + [outside], force_http=True)

    def test_batch_native_progress_does_not_mix_absolute_and_local_numbers(self):
        with contextlib.closing(sqlite3.connect(':memory:')) as db:
            db.execute('CREATE TABLE anime_work(id INTEGER PRIMARY KEY,episode_count INTEGER,episode_start_number INTEGER)')
            db.execute('INSERT INTO anime_work VALUES(1,500,221)')
            rows=[(Path(f'/Library/Show/[Group] Show - {index}.mkv'),1,None,'preexisting-raw','main_video') for index in (221,300,500,501,720)]
            self.assertEqual([1,80,280,281,500],[row[2] for row in playback._normalize_native_rows(db,1,rows,500)])
    def test_four_digit_episode_survives_index_and_playback(self):
        for number in (999, 1000, 1105, 10000):
            name = f'[SBSUB][CONAN][{number}][WEBRIP][1080P][AVC_AAC].mp4'
            self.assertEqual((None, number), external._episode_hint(name))
            self.assertEqual(number, playback._episode(Path(name), expected_count=number))

    def test_technical_numbers_and_film_numbers_are_not_episodes(self):
        for name in ('Movie15.mkv', 'Show [1080p][x264][ABCD1234].mkv', 'Show (2026).mp4'):
            self.assertIsNone(parse_episode(name)[1], name)
        self.assertIsNone(parse_episode('Show 44 - CLOUDY BEACH.mkv', 12)[1])
        self.assertEqual(13, parse_episode('Show - 13.mkv', 12)[1])

    def test_episode_buckets_do_not_create_extra_editions(self):
        paths = [Path('/Library/Show/[Group] Show BDRip/0001-0100/[Group] Show - 01.mkv'),
                 Path('/Library/Show/[Group] Show BDRip/0101-0200/[Group] Show - 101.mkv'),
                 Path('/Library/Show/[Group] Show BDRip/2022 1033-/[Group] Show - 1033.mkv')]
        result = editions.classify(paths)
        self.assertEqual(1, len({row[0] for row in result.values()}))
        self.assertTrue(all('BDRip' in row[1] for row in result.values()))

    def test_genuine_editions_remain_separate(self):
        paths = [Path('/Library/Show/BDRip/0001-0100/[A] Show - 01.mkv'),
                 Path('/Library/Show/DVDRip/0101-0200/[A] Show - 101.mkv'),
                 Path('/Library/Show/BDRip/0101-0200/[B] Show - 101.mkv')]
        self.assertEqual(3, len({row[0] for row in editions.classify(paths).values()}))

    def test_ranges_are_not_seasons_or_work_titles(self):
        self.assertEqual((1, 100), layout.episode_segment('0001-0100'))
        self.assertEqual((993, 1032), layout.episode_segment('2021 993-1032'))
        self.assertEqual((1033, None), layout.episode_segment('2022 1033-'))
        for name in ('Season 2', '100-1', '1996', 'ONE PIECE'):
            self.assertIsNone(layout.episode_segment(name))

    def test_franchise_directory_does_not_assign_a_remake_year(self):
        self.assertEqual(('ドラえもん',None),external._catalog_directory_hint('『1979_04－2026_03』『「ドラえもん」シリーズ』'))
        root=Path('/Library')
        hints=external._title_hints(root,root/'『1996_10－2026_09』『「名探偵コナン」シリーズ』'/'2021 993-1032'/'[SBSUB][CONAN][1000].mp4','local')
        self.assertTrue(any(item[0]=='名探偵コナン' for item in hints))
        self.assertFalse(any('993-1032' in item[0] for item in hints))

    def test_movie_under_a_tv_franchise_is_not_assigned_to_the_tv_work(self):
        with contextlib.closing(sqlite3.connect(':memory:')) as db:
            db.execute('CREATE TABLE anime_work(id INTEGER PRIMARY KEY,media_code TEXT,start_month TEXT,title_ja TEXT,title_zh_hans TEXT,title_en TEXT)')
            db.execute('INSERT INTO anime_work VALUES(1,\'tv\',\'1996-01\',\'名探偵コナン\',\'名侦探柯南\',\'Detective Conan\')')
            db.execute('CREATE TABLE anime_title(anime_id INTEGER,title TEXT)')
            identity,state,_=external._resolve(db,{external.normalize('名探偵コナン'):{1}},'名探偵コナン',None,'movie')
            self.assertIsNone(identity)
            self.assertEqual('unmatched',state)

    def test_a_whole_absolute_release_is_converted_consistently(self):
        mapping,scheme=normalize_sequence([221,300,500,501,720],500,221)
        self.assertEqual('absolute',scheme)
        self.assertEqual([1,80,280,281,500],[mapping[value] for value in [221,300,500,501,720]])
        mapping,scheme=normalize_sequence([1,100,300,500],500,221)
        self.assertEqual('local',scheme)
        self.assertEqual(300,mapping[300])

    def test_overlapping_subset_does_not_guess_an_offset(self):
        mapping,scheme=normalize_sequence([300,301],500,221)
        self.assertEqual('unresolved',scheme)
        self.assertEqual(300,mapping[300])


if __name__ == '__main__':
    unittest.main()
