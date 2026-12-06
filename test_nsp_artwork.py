"""Artwork replacement regressions using synthetic unsigned NSPs."""
from pathlib import Path
import mmap, struct, sys, tempfile, threading, unittest, zlib, random
sys.path.insert(0, str(Path(__file__).parent / 'src'))
from PIL import Image
import engine, verify_format as vf
from artwork import artwork_bytes
from nsp_artwork import replace_artwork, inspect_nsp, inspect_storage, replace_storage, STORAGE_FIELDS, STORAGE_PRESET, patch_storage, inspect_metadata, replace_metadata, patch_metadata, parse_title_version, metadata_values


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

    def test_display_version_patch_preserves_unrelated_bytes(self):
        nacp = bytes(range(256)) * 64
        expected = bytearray(nacp)
        expected[0x3060:0x3070] = b'1.2.3'.ljust(16, b'\0')
        self.assertEqual(patch_metadata(nacp, {'display_version': '1.2.3'}), bytes(expected))
        for value in ('', 'x'*16, 'é'*8, 'x\0y'):
            with self.assertRaises(ValueError):
                patch_metadata(nacp, {'display_version': value})
        for value in (-1, 2**32, True):
            with self.assertRaises(ValueError):
                parse_title_version(value)

    def test_compressed_titles_cannot_be_overwritten_as_utf8(self):
        nacp = bytearray(0x4000)
        nacp[:6] = b'\x04\x00\xaa\xbb\xcc\xdd'
        nacp[0x3215] = 1
        for name in ('title','publisher'):
            with self.assertRaisesRegex(ValueError, 'title format'):
                patch_metadata(bytes(nacp), {name:'New'})
        changed = patch_metadata(bytes(nacp), {'display_version':'1.2.3'})
        self.assertEqual(changed[:0x3000], bytes(nacp[:0x3000]))
        self.assertEqual(changed[0x3215], 1)

    @staticmethod
    def compressed_nacp(raw):
        compressor = zlib.compressobj(level=9, wbits=-15)
        payload = compressor.compress(raw) + compressor.flush()
        assert len(payload) <= 0x2ffe
        nacp = bytearray(0x4000)
        nacp[:2] = struct.pack('<H', len(payload))
        nacp[2:2+len(payload)] = payload
        nacp[0x3215] = 1
        return bytes(nacp)

    def test_compressed_titles_32_slots_and_preserve_other_fields(self):
        raw = bytearray(0x6000)
        raw[:4] = b'Old\0'
        raw[0x200:0x204] = b'Pub\0'
        at = 31 * 0x300
        raw[at:at+4] = b'Alt\0'
        original = bytearray(self.compressed_nacp(raw))
        original[0x3070:0x3078] = bytes(range(8))
        original = bytes(original)
        values = metadata_values(original)
        self.assertEqual(values['language_capacity'], 32)
        self.assertIsNone(values['titles_error'])
        self.assertEqual([x['slot'] for x in values['localized']], [0,31])
        changed = patch_metadata(original, {'title':'新しい'})
        self.assertEqual(changed[0x3000:], original[0x3000:])
        size = struct.unpack_from('<H', changed)[0]
        expected = bytearray(raw)
        for offset in (0,at):
            expected[offset:offset+0x200] = '新しい'.encode().ljust(0x200,b'\0')
        self.assertEqual(zlib.decompress(changed[2:2+size], -15), expected)
        self.assertEqual(patch_metadata(changed, {'title':'新しい'}), changed)
        version = patch_metadata(original, {'display_version':'1.2.1'})
        self.assertEqual(version[:0x3000], original[:0x3000])

    def test_compressed_title_invalid_streams_and_unknown_format(self):
        for raw in (bytes(0x3000), bytes(0x6001), bytes(0x20000)):
            bad = self.compressed_nacp(raw)
            self.assertIsNotNone(metadata_values(bad)['titles_error'])
            with self.assertRaises(ValueError):
                patch_metadata(bad, {'title':'New'})
        valid = bytearray(self.compressed_nacp(bytes(0x6000)))
        size = struct.unpack_from('<H', valid)[0]
        for wrong_size in (0, 0x2fff, size-1, size+1):
            bad = bytearray(valid)
            struct.pack_into('<H', bad, 0, wrong_size)
            self.assertIsNotNone(metadata_values(bad)['titles_error'])
        valid[0x3215] = 2
        self.assertIsNotNone(metadata_values(valid)['titles_error'])
        with self.assertRaisesRegex(ValueError, 'Unknown'):
            patch_metadata(valid, {'publisher':'New'})
        self.assertEqual(patch_metadata(valid, {'display_version':'1'})[:0x3000], valid[:0x3000])

    def test_compressed_title_overflow_refused(self):
        rng = random.Random(1)
        raw = bytearray(0x6000)
        # Nearly incompressible publisher bytes plus part of each title,
        # while the rest of each title is highly compressible.
        # Exercise the capacity guard directly with a valid-length block.
        from nsp_artwork import _encode_titles
        with self.assertRaisesRegex(ValueError, 'storage capacity'):
            _encode_titles(rng.randbytes(len(raw)), 1)

    def test_compressed_metadata_repack_preserves_program(self):
        import nup_tools as nt, nup_format as nf
        raw = bytearray(0x6000)
        raw[:4] = b'Old\0'
        raw[31*0x300:31*0x300+4] = b'Alt\0'
        nacp = self.compressed_nacp(raw)
        with nt.nsp_packages(self.source) as packages:
            package = packages[0]
            package.metadata = [(t,d) for t,d in package.metadata if t!=2] + [(2,nacp)]
            nup = self.root/'compressed.nup'
            nf.pack(packages,nup)
        source = self.root/'compressed.nsp'
        nt.nup_to_nsp(nup,source)
        self.assertEqual(inspect_metadata(source)['metadata']['language_capacity'],32)
        program, files = self.contents(source)
        replace_metadata(source,self.output,{'title':'New','publisher':'Publisher'})
        new_program, new_files = self.contents(self.output)
        self.assertEqual(new_program,program)
        self.assertEqual(new_files['control.nacp'][0x3000:],files['control.nacp'][0x3000:])
        values = inspect_metadata(self.output)['metadata']
        self.assertEqual(values['titles_data_format'],1)
        self.assertEqual([x['slot'] for x in values['localized']],[0,31])
        self.assertTrue(all(x['title']=='New' and x['publisher']=='Publisher' for x in values['localized']))

    def test_localized_fields_preserve_unused_slots(self):
        nacp = bytearray(0x4000)
        nacp[0:4] = b'Old\0'
        nacp[0x300:0x304] = b'Alt\0'
        expected = bytearray(nacp)
        for slot in (0, 1):
            at = slot * 0x300
            expected[at:at + 0x200] = b'New'.ljust(0x200, b'\0')
            expected[at + 0x200:at + 0x300] = b'Pub'.ljust(0x100, b'\0')
        self.assertEqual(patch_metadata(bytes(nacp), {'title':'New','publisher':'Pub'}), bytes(expected))

    def test_metadata_repack_and_internal_version_are_independent(self):
        before = self.source.read_bytes()
        program, files = self.contents(self.source)
        initial = inspect_metadata(self.source)
        report = replace_metadata(self.source, self.output, {'display_version':'1.2.3'})
        self.assertTrue(report['verified'])
        new_program, new_files = self.contents(self.output)
        self.assertEqual(program, new_program)
        files['control.nacp'] = patch_metadata(files['control.nacp'], {'display_version':'1.2.3'})
        self.assertEqual(files, new_files)
        current = inspect_metadata(self.output)
        self.assertEqual(current['metadata']['display_version'], '1.2.3')
        self.assertEqual(current['title_version'], initial['title_version'])
        second = self.root / 'metadata.nsp'
        replace_metadata(self.output, second, {'title':'New','publisher':'Publisher'}, artwork=self.art, title_version='0x10000')
        self.assertEqual(self.contents(second)[0], program)
        values = inspect_metadata(second)
        self.assertEqual(values['title_version'], 65536)
        self.assertEqual(values['metadata']['display_version'], '1.2.3')
        self.assertTrue(all(x['title']=='New' and x['publisher']=='Publisher' for x in values['metadata']['localized']))
        self.assertEqual(self.contents(second)[1]['icon_AmericanEnglish.dat'], self.art)
        third = self.root / 'internal-only.nsp'
        replace_metadata(second, third, title_version=0)
        self.assertEqual(self.contents(third), self.contents(second))
        self.assertEqual(inspect_metadata(third)['title_version'], 0)
        self.assertEqual(self.source.read_bytes(), before)
        with self.assertRaises(ValueError):
            replace_metadata(self.source, self.root / 'no-change.nsp')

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
