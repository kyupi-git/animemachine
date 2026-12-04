from __future__ import annotations

import contextlib
import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from animemachine import background
from animemachine.api import tasks
from animemachine.library import external, review


class LibraryReviewTests(unittest.TestCase):
    def test_review_distinguishes_numbering_from_ordinary_unnumbered_films(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);database=root/'catalog.sqlite3'
            shutil.copyfile(Path(__file__).parents[1]/'fixtures/anime-catalog.sqlite3',database)
            with contextlib.closing(sqlite3.connect(database)) as db,db:
                external.migrate(db)
                db.execute("INSERT INTO external_library_source VALUES('local','local',?,1,'ready','','{}')",(str(root),))
                tv=db.execute("SELECT id FROM anime_work WHERE media_code='tv' LIMIT 1").fetchone()[0]
                movie=db.execute("SELECT id FROM anime_work WHERE media_code='movie' LIMIT 1").fetchone()[0]
                db.executemany("INSERT INTO external_media_file VALUES('local',?,5,1,?,?,'',NULL,NULL,NULL,NULL,'{}','')",
                    [(str(root/'TV/unknown.mkv'),tv,'verified'),(str(root/'Film/movie.mkv'),movie,'verified'),
                     (str(root/'Unknown/01.mkv'),None,'unmatched')])
            with mock.patch.object(Path,'stat',side_effect=AssertionError('review touched media')):
                numbered=review.items(database,{},kind='numbering')
                unmatched=review.items(database,{},kind='matching')
            self.assertEqual([str(root/'TV')],[row['directory'] for row in numbered['items']])
            self.assertEqual([str(root/'Unknown')],[row['directory'] for row in unmatched['items']])
            with self.assertRaises(ValueError):review.items(database,{},kind='invalid')

    def test_scheduled_explanation_contains_titles_and_no_provider_errors_or_urls(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);database=root/'catalog.sqlite3'
            shutil.copyfile(Path(__file__).parents[1]/'fixtures/anime-catalog.sqlite3',database)
            with contextlib.closing(sqlite3.connect(database)) as db:
                identity=db.execute("SELECT bgm_id FROM anime_work WHERE media_code='tv' ORDER BY id LIMIT 1").fetchone()[0]
            store=background.Store(root/'background.sqlite3')
            work=background.Work(identity,total=12)
            token=store.claim(f'ani-rss:{identity}',work,manual=True)
            store.finish(f'ani-rss:{identity}',token,error='private https://secret@example.test')
            with contextlib.closing(store.connect()) as db, db:
                db.executemany("INSERT INTO io_schedule(task_key,work_json) VALUES(?,'{}')",
                               [(f'torrent:{100000+i}',) for i in range(550)])
            with mock.patch.object(background,'for_catalog',return_value=store), \
                    mock.patch.object(Path,'stat',side_effect=AssertionError('schedule touched media')):
                result=tasks.planned(database)
            self.assertEqual('retry',result[0]['reason'])
            self.assertEqual(identity,result[0]['title']['bgm_id'])
            self.assertNotIn('example.test',json.dumps(result))
            self.assertNotIn('error',result[0])

    def test_ambiguous_mixed_numbering_is_reviewable_even_with_a_parsed_number(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);database=root/'catalog.sqlite3'
            shutil.copyfile(Path(__file__).parents[1]/'fixtures/anime-catalog.sqlite3',database)
            with contextlib.closing(sqlite3.connect(database)) as db,db:
                external.migrate(db)
                db.execute("INSERT INTO external_library_source VALUES('local','local',?,1,'ready','','{}')",(str(root),))
                tv=db.execute("SELECT id FROM anime_work WHERE media_code='tv' LIMIT 1").fetchone()[0]
                db.executemany("INSERT INTO external_media_file VALUES('local',?,5,1,?,'verified','',NULL,NULL,NULL,?,?, '')",
                               [(str(root/'Mixed/E27.mkv'),tv,27,'{"numbering":"unresolved"}'),
                                (str(root/'Local/E03.mkv'),tv,3,'{"numbering":"local"}'),
                                (str(root/'Legacy/E01.mkv'),tv,1,'')])
            with mock.patch.object(Path,'stat',side_effect=AssertionError('review touched media')):
                result=review.items(database,{},kind='numbering')
            self.assertEqual([str(root/'Mixed')],[row['directory'] for row in result['items']])

    def test_large_review_can_be_browsed_beyond_first_hundred_folders(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);database=root/'catalog.sqlite3'
            shutil.copyfile(Path(__file__).parents[1]/'fixtures/anime-catalog.sqlite3',database)
            with contextlib.closing(sqlite3.connect(database)) as db,db:
                external.migrate(db)
                db.execute("INSERT INTO external_library_source VALUES('local','local',?,1,'ready','','{}')",(str(root),))
                db.executemany("INSERT INTO external_media_file VALUES('local',?,5,1,NULL,'unmatched','',NULL,NULL,NULL,NULL,'{}','')",
                               [(str(root/f'Unknown {i:03}'/'01.mkv'),) for i in range(201)])
            rows=[];after=0
            for expected,more in [(100,True),(100,True),(1,False)]:
                result=review.items(database,{},after=after)
                self.assertEqual(expected,len(result['items']))
                self.assertEqual(more,result['hasMore'])
                after=result['next'];rows.extend(row['directory'] for row in result['items'])
            self.assertEqual(201,len(set(rows)))
            for invalid in (-1,True,1.5,1000001):
                with self.assertRaises(ValueError):review.items(database,{},after=invalid)

    def test_task_explanation_advances_expired_waiting_windows_without_network_queries(self):
        with tempfile.TemporaryDirectory() as raw, mock.patch.dict('os.environ', {'ANM_STATE_DIR':raw}):
            database=Path(raw)/'catalog.sqlite3'
            shutil.copyfile(Path(__file__).parents[1]/'fixtures/anime-catalog.sqlite3',database)
            with contextlib.closing(sqlite3.connect(database)) as db,db:
                identity,anime_id=db.execute("SELECT bgm_id,id FROM anime_work WHERE media_code='tv' LIMIT 1").fetchone()
                db.execute('UPDATE anime_work SET episode_count=12 WHERE id=?',(anime_id,))
            stamp=background.time.time()-220*background.HOUR
            store=background.for_catalog(database);work=background.Work(identity,total=12)
            store.observe(f'ani-rss:{identity}',work,12,stamp,now=stamp)
            token=store.claim(f'ani-rss:{identity}',work,manual=True,now=stamp+212*background.HOUR)
            store.finish(f'ani-rss:{identity}',token,now=stamp+212*background.HOUR)
            with mock.patch.object(Path,'stat',side_effect=AssertionError('task explanation touched media')):
                result=tasks.planned(database)
            self.assertEqual('end_guard_gap',result[0]['reason'])
            self.assertEqual(stamp+333*background.HOUR,result[0]['nextCheckAt'])


if __name__=='__main__':unittest.main()
