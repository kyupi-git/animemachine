from __future__ import annotations

import contextlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from animemachine.library import edition_review, editions, external


class EditionReviewTests(unittest.TestCase):
    def rows(self,folder,episodes):
        return [(Path('/Library/Show')/folder/f'[Group] Show - {episode:04d}.mkv',1024,episode,'preexisting','main_video') for episode in episodes]

    def test_coverage_precedes_preferred_source_and_resolution(self):
        result=edition_review.compare(self.rows('BDRip 2160p',range(1,12))+self.rows('WEB 1080p',range(1,13)),{})
        self.assertEqual('primary',result['recommendation'])
        self.assertIn('WEB',result['preferredEdition'])
        self.assertEqual([0,1],[row['missingKnown'] for row in result['editions']])
        self.assertEqual([1,0],[row['uniqueEpisodes'] for row in result['editions']])

    def test_complementary_coverage_and_unknown_numbers_never_suggest_replacement(self):
        rows=self.rows('BDRip',range(1,7))+self.rows('DVDRip',range(7,13))
        result=edition_review.compare(rows,{})
        self.assertEqual('complementary',result['recommendation'])
        self.assertFalse(any(row['recommended'] for row in result['editions']))
        unknown=(Path('/Library/Show/BDRip/Show.mkv'),1024,None,'preexisting','main_video')
        self.assertEqual('review',edition_review.compare([*rows,unknown],{})['recommendation'])

    def test_buckets_duplicates_and_bonus_videos_do_not_create_false_editions(self):
        rows=self.rows('BDRip/0001-0100',[1])+self.rows('BDRip/0101-0200',[101])
        bonus=(Path('/Library/Show/WEB/NCOP.mkv'),1024,None,'preexisting','bonus_video')
        self.assertIsNone(edition_review.compare([*rows,*rows,bonus],{}))

    def test_bare_episode_1080_is_not_resolution_and_interlaced_is_preserved(self):
        self.assertEqual('',editions.attributes(Path('/Library/Show/Show - 1080.mkv'))[3])
        self.assertEqual('1080i',editions.attributes(Path('/Library/Show/Show - 01 [1080i].mkv'))[3])
        self.assertEqual('1080p',editions.attributes(Path('/Library/Show/Show - 01 [1920x1080].mkv'))[3])

    def test_repeated_episode_files_in_one_edition_are_reported_without_a_preferred_copy(self):
        rows=self.rows('BDRip',[1,2])
        rows.append((Path('/Library/Show/BDRip/[Group] Show - 0001v2.mkv'),1024,1,'preexisting','main_video'))
        result=edition_review.compare(rows,{})
        self.assertEqual('duplicates',result['recommendation'])
        self.assertEqual(1,result['editions'][0]['duplicateFiles'])
        self.assertFalse(result['editions'][0]['recommended'])

    def test_index_review_does_not_read_media_or_include_other_libraries(self):
        with tempfile.TemporaryDirectory() as temp:
            db_path=Path(temp)/'catalog.sqlite3'
            root=Path(temp)/'Sleeping Library'
            config={'deployment':{'libraryUncRoot':str(root)}}
            with contextlib.closing(sqlite3.connect(db_path)) as db,db:
                db.execute('CREATE TABLE anime_work(id INTEGER PRIMARY KEY,bgm_id INTEGER,episode_count INTEGER,title_ja TEXT,title_zh_hans TEXT,title_en TEXT)')
                db.executemany('INSERT INTO anime_work VALUES(?,?,12,?,?,?)',[(1,10,'作品','作品','Title'),(2,20,'Other','Other','Other')])
                external.migrate(db)
                db.execute("INSERT INTO external_library_source VALUES('local','local',?,1,'ready','','{}')",(str(root),))
                for anime_id,path in [(1,root/'Show'/'BDRip'/'[Group] Show - 01.mkv'),
                                      (1,root/'Show'/'WEB'/'[Group] Show - 01.mkv'),
                                      (2,Path(temp)/'Readonly/BDRip/Other - 01.mkv'),
                                      (2,Path(temp)/'Readonly/WEB/Other - 01.mkv')]:
                    db.execute("INSERT INTO external_media_file VALUES('local',?,1024,1,?,'verified','',NULL,NULL,NULL,1,'{}','')",(str(path),anime_id))
            edition_review.search_name('load packaged name normalization')
            with mock.patch.object(Path,'stat',side_effect=AssertionError('media stat')),mock.patch.object(Path,'open',side_effect=AssertionError('media open')):
                result=edition_review.review(db_path,config)
                self.assertEqual(1,len(result['items']))
                self.assertEqual(10,result['items'][0]['bgm_id'])
                self.assertEqual([],edition_review.review(db_path,config,query='not found')['items'])
                self.assertEqual([],edition_review.review(db_path,config,after=10)['items'])

    def test_selected_editions_generate_a_non_destructive_organization_list(self):
        from animemachine.catalog import service
        import json
        import shutil
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            database=root/'catalog.sqlite3'
            shutil.copyfile(Path(__file__).parents[1]/'fixtures/anime-catalog.sqlite3',database)
            config=json.loads(service.EXAMPLE_CONFIG.read_text(encoding='utf-8'))
            library=root/'Library';config['deployment']['libraryUncRoot']=str(library)
            with contextlib.closing(sqlite3.connect(database)) as db,db:
                external.migrate(db)
                anime_id,bgm=db.execute('SELECT id,bgm_id FROM anime_work ORDER BY id LIMIT 1').fetchone()
                db.execute("INSERT INTO external_library_source VALUES('local','local',?,1,'ready','','{}')",(str(library),))
                for medium in ('BDRip','DVDRip'):
                    for number in (1,2):
                        path=library/'Scattered'/medium/'0001-0100'/f'[Group] Show - {number:02}.mkv'
                        db.execute("INSERT INTO external_media_file VALUES('local',?,5,1,?,'verified','',NULL,NULL,NULL,?,'{}','')",(str(path),anime_id,number))
            work=edition_review.review(database,config)['items'][0]
            chosen=work['editions'][0]
            with mock.patch.object(Path,'stat',side_effect=AssertionError('preview accessed media')):
                result=edition_review.propose(database,config,{'bgmId':bgm,'editions':[chosen['id']]})
            self.assertEqual(2,len(result['mappings']))
            self.assertTrue(all('0001-0100' in row['target'] for row in result['mappings']))
            medium='BDRip' if 'BDRip' in chosen['label'] else 'DVDRip'
            self.assertTrue(all(medium in Path(row['source']).parts for row in result['mappings']))
            self.assertTrue(all(Path(row['target']).is_relative_to(library) for row in result['mappings']))
            self.assertTrue(all(row['bgmId']==bgm for row in result['mappings']))
            with self.assertRaisesRegex(ValueError,'media_inventory_changed'):
                edition_review.propose(database,config,{'bgmId':bgm,'editions':['old-id']})


if __name__=='__main__':
    unittest.main()
