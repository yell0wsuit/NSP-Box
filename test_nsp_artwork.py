"""Artwork replacement regressions using synthetic unsigned NSPs."""
from pathlib import Path
import mmap, struct, sys, tempfile, threading, unittest
sys.path.insert(0, str(Path(__file__).parent / 'src'))
from PIL import Image
import engine, verify_format as vf
from artwork import artwork_bytes
from nsp_artwork import replace_artwork, inspect_nsp, inspect_storage, replace_storage, STORAGE_FIELDS, STORAGE_PRESET, patch_storage


class NspArtworkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        game = self.root / 'Game'
        (game / 'exefs').mkdir(parents=True)
        (game / 'romfs').mkdir()
        npdm = bytearray(0x100)
        npdm[:4] = b'META'
        struct.pack_into('<II', npdm, 0x70, 0x80, 0x80)
        npdm[0x80:0x84] = b'ACI0'
        struct.pack_into('<Q', npdm, 0x90, 0x0400111122220000)
        (game / 'exefs/main.npdm').write_bytes(npdm)
        (game / 'exefs/main').write_bytes(b'NSO0' + bytes(512))
        (game / 'romfs/data').write_bytes(bytes(range(256)) * 40000)
        self.source = self.root / 'Game.nsp'
        self.output = self.root / 'Game-artwork.nsp'
        engine.build(engine.find_snapshots(game)[0][0], self.source, 'Original', '1.0', verify=False)
        image = self.root / 'art.png'
        Image.new('RGB', (400, 300), 'blue').save(image)
        self.art = artwork_bytes(image)

    def tearDown(self):
        self.tmp.cleanup()

    def contents(self, path):
        with path.open('rb') as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            entries = vf.partition(vf.Region(mm))
            program = next((name, vf.digest(data)) for name, data in entries.items() if data[0x205] == 0)
            control = next(vf.nca_sections(data) for data in entries.values() if data[0x205] == 2)
            files = {name: bytes(data) for name, data in vf.romfs_files(control[2][0][1]).items()}
            return program, files

    def test_add_and_replace_preserve_program_and_nacp(self):
        before = self.source.read_bytes()
        program, files = self.contents(self.source)
        self.assertEqual(inspect_nsp(self.source)['packages_info'][0]['title_id'], '0400111122220000')
        report = replace_artwork(self.source, self.output, self.art)
        self.assertTrue(report['verified'])
        self.assertEqual(report['icons_replaced'], 18)
        new_program, new_files = self.contents(self.output)
        self.assertEqual(program, new_program)
        self.assertEqual(files['control.nacp'], new_files['control.nacp'])
        self.assertEqual(new_files['icon_AmericanEnglish.dat'], self.art)
        self.assertEqual(self.source.read_bytes(), before)
        second = self.root / 'second.nsp'
        image = self.root / 'second.png'
        Image.new('RGB', (256, 256), 'red').save(image)
        red = artwork_bytes(image)
        replace_artwork(self.output, second, red, verify=False)
        self.assertEqual(self.contents(second)[0], program)
        self.assertEqual(self.contents(second)[1]['icon_Japanese.dat'], red)

    def test_storage_patch_preserves_every_other_byte(self):
        original = bytes(range(256)) * 64
        expected = bytearray(original)
        for offset in STORAGE_FIELDS.values():
            struct.pack_into('<Q', expected, offset, 0x4000)
        self.assertEqual(patch_storage(original, STORAGE_PRESET), bytes(expected))
        for invalid in (-1, 2**63, 'bad', True):
            with self.assertRaises(ValueError):
                patch_storage(original, {'TemporaryStorageSize': invalid})
        with self.assertRaises(ValueError):
            patch_storage(original[:-1], STORAGE_PRESET)
        with self.assertRaises(ValueError):
            patch_storage(original, {'unknown': 1})

    def test_storage_repack_preserves_program_and_icons(self):
        decorated = self.root / 'decorated.nsp'
        replace_artwork(self.source, decorated, self.art, verify=False)
        original = decorated.read_bytes()
        program, files = self.contents(decorated)
        self.assertEqual(inspect_storage(decorated)['storage'], dict.fromkeys(STORAGE_FIELDS, 0))
        report = replace_storage(decorated, self.output, STORAGE_PRESET)
        self.assertTrue(report['verified'])
        self.assertEqual(inspect_storage(self.output)['storage'], STORAGE_PRESET)
        new_program, new_files = self.contents(self.output)
        self.assertEqual(program, new_program)
        files['control.nacp'] = patch_storage(files['control.nacp'], STORAGE_PRESET)
        self.assertEqual(files, new_files)
        self.assertEqual(decorated.read_bytes(), original)
        second = self.root / 'partial.nsp'
        replace_storage(self.output, second, {'TemporaryStorageSize': '0x8000'}, verify=False)
        self.assertEqual(inspect_storage(second)['storage'], dict(STORAGE_PRESET, TemporaryStorageSize=0x8000))

    def test_cancel_and_no_overwrite(self):
        event = threading.Event()
        def notify(stage, value):
            if stage == 'Copying unchanged Program NCA':
                event.set()
        with self.assertRaises(InterruptedError):
            replace_artwork(self.source, self.output, self.art, notify=notify, cancel=event)
        self.assertFalse(self.output.exists())
        self.assertFalse(list(self.root.glob('*.partial')))
        self.output.write_bytes(b'keep')
        with self.assertRaises(ValueError):
            replace_artwork(self.source, self.output, self.art)
        self.assertEqual(self.output.read_bytes(), b'keep')
        with self.assertRaises(ValueError):
            replace_artwork(self.source, self.source, self.art)

    def test_bad_artwork_and_corrupt_program_refused(self):
        with self.assertRaises(ValueError):
            replace_artwork(self.source, self.output, b'')
        with self.source.open('r+b') as f, mmap.mmap(f.fileno(), 0) as mm:
            program = next(data for data in vf.partition(vf.Region(mm)).values() if data[0x205] == 0)
            pos = program.offset + len(program) - 1
            mm[pos] ^= 1
        with self.assertRaisesRegex(ValueError, 'Program NCA hash mismatch'):
            replace_artwork(self.source, self.output, self.art, verify=False)
        self.assertFalse(self.output.exists())
        self.assertFalse(list(self.root.glob('*.partial')))


if __name__ == '__main__':
    unittest.main()
