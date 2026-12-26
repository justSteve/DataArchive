"""Reorg verdicts: what Downloads keeps, and what an archive's contents decide."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'tools'))
import reorg_inspect as ri  # noqa: E402

MB = 1_000_000


def dl(below, size=5 * MB, prog=False, head=b''):
    return ri.downloads_verdict(below, size, prog, lambda: head)


class Downloads(unittest.TestCase):
    def test_media_is_kept(self):
        for name in ('trip.mp4', 'song.mp3', 'IMG_1.heic', 'scan.jpg'):
            self.assertEqual(dl(name)[0], 'keep', name)

    def test_program_files_are_dropped(self):
        for name in ('setup.exe', 'tool.msi', 'Cursor.AppImage', 'driver\\x.sys'):
            self.assertEqual(dl(name), ('drop', ri.W_PROGRAM), name)

    def test_documents_are_not_media(self):
        self.assertEqual(dl('manual.pdf'), ('drop', ri.W_OTHER))
        self.assertEqual(dl('Thumbs.db'), ('drop', ri.W_OTHER))

    def test_keys_and_databases_go_to_steve_not_the_bin(self):
        for name in ('server.pem', 'site.PublishSettings', 'export.bacpac', 'bank.ofx'):
            self.assertEqual(dl(name), ('review', ri.W_GUARDED), name)

    def test_a_picture_inside_a_program_folder_or_saved_page_is_not_kept(self):
        self.assertEqual(dl('squashfs-root\\code.png', prog=True), ('drop', ri.W_ASSET))
        self.assertEqual(dl('margaret_files\\logo.jpg'), ('drop', ri.W_ASSET))
        self.assertEqual(dl('Vacation\\beach.jpg')[0], 'keep')

    def test_a_nameless_file_is_opened_and_surfaced_when_that_does_not_settle_it(self):
        self.assertEqual(dl('abc123', head=b'MZ\x90\x00'), ('drop', ri.W_PROGRAM))
        self.assertEqual(dl('abc123', head=b'%PDF-1.4'), ('drop', ri.W_OTHER))
        self.assertEqual(dl('abc123', head=b'\x00\x00\x00\x18ftypmp42')[0], 'review')
        self.assertEqual(dl('abc123', head=b'\x01\x02\x03\x04'), ('review', ri.W_UNKNOWN))


class Archives(unittest.TestCase):
    def test_photos_inside_mean_unpack_even_from_downloads(self):
        members = [('2018/a.jpg', 3 * MB), ('2018/b.jpg', 4 * MB), ('index.html', 1000)]
        self.assertEqual(ri.archive_verdict(members, True), ('unpack', ri.W_ARC_MEDIA))

    def test_small_icons_are_not_media(self):
        members = [('app/icon.png', 4000)] * 50 + [('app/main.js', 2 * MB)]
        self.assertEqual(ri.archive_verdict(members, True), ('drop', ri.W_ARC_NOMEDIA_DL))

    def test_outside_downloads_documents_are_worth_unpacking_and_installers_are_not(self):
        self.assertEqual(ri.archive_verdict([('letters/a.doc', 50_000)], False), ('unpack', ri.W_ARC_PERSONAL))
        self.assertEqual(ri.archive_verdict([('setup.exe', 9 * MB), ('x.dll', MB)], False), ('drop', ri.W_ARC_PROGRAM))

    def test_a_key_in_a_downloads_archive_is_surfaced(self):
        self.assertEqual(ri.archive_verdict([('site/app.js', MB), ('site/cert.pfx', 3000)], True),
                         ('review', ri.W_GUARDED))
        sample = [('course/demo.mdf', MB), ('course/video-notes.txt', 30 * MB)]
        self.assertEqual(ri.archive_verdict(sample, True), ('drop', ri.W_ARC_NOMEDIA_DL))


class Sniff(unittest.TestCase):
    def test_first_bytes(self):
        self.assertEqual(ri.sniff(b'\xff\xd8\xff\xe0'), 'media')
        self.assertEqual(ri.sniff(b'\x7fELF'), 'program')
        self.assertEqual(ri.sniff(b'PK\x03\x04'), 'archive')
        self.assertEqual(ri.sniff(b'plain words\n'), 'text')
        self.assertIsNone(ri.sniff(b''))


if __name__ == '__main__':
    unittest.main()
