"""Edit control metadata or artwork in an unsigned plaintext NSP-Box application.

Only the small Control and Meta NCAs are rebuilt. Program NCA bytes are copied
and hashed in bounded chunks, without extracting or indexing the game RomFS.
"""
from contextlib import contextmanager
from pathlib import Path
import hashlib, io, mmap, os, re, struct, tempfile, uuid, zlib
from PIL import Image
import container_format as fmt
import verify_format as vf
from nup_format import Source, check, commit_file, require, safe_name

LANGUAGES = ('AmericanEnglish', 'BritishEnglish', 'Japanese', 'French', 'German',
             'LatinAmericanSpanish', 'Spanish', 'Italian', 'Dutch', 'CanadianFrench',
             'Portuguese', 'Russian', 'Korean', 'TraditionalChinese', 'SimplifiedChinese',
             'BrazilianPortuguese', 'Polish', 'Thai')
CHUNK = 4 * 1024 * 1024
SMALL_NCA_LIMIT = 64 * 1024 * 1024
STORAGE_FIELDS = {
    'UserAccountSaveDataSize': 0x3080,
    'UserAccountSaveDataJournalSize': 0x3088,
    'TemporaryStorageSize': 0x3168,
}
STORAGE_PRESET = dict.fromkeys(STORAGE_FIELDS, 0x4000)
DISPLAY_VERSION_OFFSET = 0x3060
METADATA_FIELDS = {'title': 0x200, 'publisher': 0x100, 'display_version': 0x10}


def parse_storage_size(value):
    """Accept decimal or 0x-prefixed byte counts within signed Int64 range."""
    if isinstance(value, str):
        value = int(value, 16 if value.lower().startswith('0x') else 10)
    require(type(value) is int and 0 <= value <= 0x7fffffffffffffff,
            'Storage byte counts must be nonnegative and fit Int64.')
    return value


def storage_values(nacp):
    require(len(nacp) == 0x4000, 'Expected a standard 0x4000-byte NACP.')
    return {name: struct.unpack_from('<Q', nacp, offset)[0]
            for name, offset in STORAGE_FIELDS.items()}


def patch_storage(nacp, overrides):
    storage_values(nacp)
    require(bool(overrides) and set(overrides) <= STORAGE_FIELDS.keys(),
            'Choose at least one recognized storage field.')
    data = bytearray(nacp)
    for name, value in overrides.items():
        struct.pack_into('<Q', data, STORAGE_FIELDS[name], parse_storage_size(value))
    return bytes(data)


def _text_field(value, size):
    require(isinstance(value, str) and bool(value.strip()) and '\0' not in value,
            'Metadata must be nonempty text without NUL characters.')
    encoded = value.encode('utf-8')
    require(len(encoded) < size, f'Metadata exceeds {size - 1} UTF-8 bytes.')
    return encoded.ljust(size, b'\0')


def _read_text(data):
    return data.split(b'\0', 1)[0].decode('utf-8', 'replace')


def _decode_titles(nacp):
    """Switchbrew NACP TitlesDataFormat; raw RFC 1951 stream, not a zlib wrapper."""
    require(len(nacp) == 0x4000, 'Expected a standard 0x4000-byte NACP.')
    kind = nacp[0x3215]
    if kind == 0:
        return bytearray(nacp[:0x3000])
    require(kind == 1, f'Unknown NACP title format {kind}.')
    size = struct.unpack_from('<H', nacp, 0)[0]
    require(0 < size <= 0x2ffe, 'Invalid compressed NACP title format: size out of bounds.')
    try:
        decoder = zlib.decompressobj(wbits=-15)
        raw = decoder.decompress(nacp[2:2 + size], 0x6001)
    except zlib.error as error:
        raise ValueError('Invalid compressed NACP title format: malformed DEFLATE.') from error
    require(len(raw) == 0x6000 and decoder.eof and not decoder.unconsumed_tail
            and not decoder.unused_data,
            'Invalid compressed NACP title format: expected exactly 32 complete language entries.')
    return bytearray(raw)


def _encode_titles(raw, kind):
    if kind == 0:
        require(len(raw) == 0x3000, 'Invalid uncompressed NACP title size.')
        return bytes(raw)
    require(kind == 1 and len(raw) == 0x6000, 'Invalid compressed NACP title size or format.')
    compressor = zlib.compressobj(level=9, wbits=-15)
    compressed = compressor.compress(raw) + compressor.flush()
    require(len(compressed) <= 0x2ffe,
            'Edited NACP titles exceed the 0x2FFE-byte compressed storage capacity.')
    return (struct.pack('<H', len(compressed)) + compressed).ljust(0x3000, b'\0')


def metadata_values(nacp):
    require(len(nacp) == 0x4000, 'Expected a standard 0x4000-byte NACP.')
    localized = []
    titles_format = nacp[0x3215]
    error = None
    try:
        raw = _decode_titles(nacp)
    except ValueError as exc:
        error = str(exc)
    else:
        for slot in range(len(raw) // 0x300):
            offset = slot * 0x300
            title = _read_text(raw[offset:offset + 0x200])
            publisher = _read_text(raw[offset + 0x200:offset + 0x300])
            if title or publisher:
                localized.append({'slot': slot, 'title': title, 'publisher': publisher})
    return {'display_version': _read_text(nacp[DISPLAY_VERSION_OFFSET:DISPLAY_VERSION_OFFSET + 0x10]),
            'localized': localized, 'titles_data_format': titles_format,
            'titles_error': error, 'language_capacity': {0: 16, 1: 32}.get(titles_format)}


def validate_metadata(overrides):
    require(set(overrides) <= METADATA_FIELDS.keys(), 'Unknown metadata field.')
    return {name: _text_field(value, METADATA_FIELDS[name]) for name, value in overrides.items()}


def patch_metadata(nacp, overrides):
    require(len(nacp) == 0x4000, 'Expected a standard 0x4000-byte NACP.')
    encoded = validate_metadata(overrides)
    data = bytearray(nacp)
    # Preserve the original compressed bytes for non-title edits, even if
    # an unknown title format is encountered.
    if 'title' in encoded or 'publisher' in encoded:
        raw = _decode_titles(nacp)
        slots = [slot for slot in range(len(raw) // 0x300)
                 if _read_text(raw[slot * 0x300:slot * 0x300 + 0x200])
                 or _read_text(raw[slot * 0x300 + 0x200:(slot + 1) * 0x300])]
        require(bool(slots), 'No populated NACP language slots; cannot edit localized text.')
        original = bytes(raw)
        for slot in slots:
            at = slot * 0x300
            if 'title' in encoded:
                raw[at:at + 0x200] = encoded['title']
            if 'publisher' in encoded:
                raw[at + 0x200:at + 0x300] = encoded['publisher']
        if raw != original:
            data[:0x3000] = _encode_titles(raw, nacp[0x3215])
    if 'display_version' in encoded:
        data[DISPLAY_VERSION_OFFSET:DISPLAY_VERSION_OFFSET + 0x10] = encoded['display_version']
    return bytes(data)


def parse_title_version(value):
    if isinstance(value, str):
        value = int(value, 16 if value.lower().startswith('0x') else 10)
    require(type(value) is int and 0 <= value <= 0xffffffff,
            'Internal CNMT version must be an unsigned 32-bit integer.')
    return value


@contextmanager
def _source(path, cancel):
    source = Source.path(path)
    require(source.size >= 16, 'Expected a plaintext NSP.')
    old_checkpoint = vf.checkpoint
    with fmt.isolated_context():
        fmt.configure(cancel)
        vf.checkpoint = lambda: check(cancel)
        try:
            with source.opener() as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as mapping:
                source.validate()
                yield source, vf.Region(mapping)
        finally:
            vf.checkpoint = old_checkpoint


def _layout(root):
    require(bytes(root[:4]) == b'PFS0', 'Expected an NSP/PFS0 container.')
    entries = vf.partition(root)
    require(len(entries) == 3, 'Expected one plaintext NSP-Box application (Program, Control, Meta).')
    by_type = {}
    for name, region in entries.items():
        require(re.fullmatch(r'[0-9a-f]{32}(?:\.cnmt)?\.nca', name) is not None,
                'Unsupported NCA filename.')
        require(len(region) >= 0xc00 and bytes(region[0x200:0x204]) == b'NCA3'
                and region[0x204] == 0 and not any(bytes(region[:0x200])),
                'Only unsigned plaintext NSP-Box packages are supported.')
        title, kind, sections = vf.nca_sections(region, verify_payload=False)
        require(kind not in by_type and kind in (0, 1, 2), 'Unsupported or duplicate NCA type.')
        require(name.endswith('.cnmt.nca') == (kind == 1), 'Unexpected NCA filename suffix.')
        by_type[kind] = (name, region, title, sections)
    program, meta, control = (by_type[k] for k in (0, 1, 2))
    tid = program[2]
    require(meta[2] == control[2] == tid, 'NCA title IDs differ.')
    require([k for k, _ in program[3]] == ['pfs', 'romfs']
            and [k for k, _ in meta[3]] == ['pfs']
            and [k for k, _ in control[3]] == ['romfs'], 'Unsupported NCA section layout.')
    for name, region, _, _ in (meta, control):
        require(len(region) <= SMALL_NCA_LIMIT, 'Control or Meta NCA exceeds the 64 MiB limit.')
        digest, _ = vf.verified_nca(region)
        require(name[:32] == digest[:16].hex(), 'Control or Meta NCA hash mismatch.')
    cnmts = vf.partition(meta[3][0][1])
    require(len(cnmts) == 1, 'Expected exactly one CNMT.')
    cnmt_name, cnmt_view = next(iter(cnmts.items()))
    require(cnmt_name.endswith('.cnmt'), 'Expected a CNMT filename.')
    cnmt = bytearray(bytes(cnmt_view))
    require(len(cnmt) >= 0x20 + 32, 'Truncated CNMT.')
    title, version, ctype, _, extra, count, meta_count = struct.unpack_from('<QIBBHHH', cnmt)
    require(title == tid and ctype == 0x80 and count == 2 and meta_count == 0
            and extra == 16 and len(cnmt) == 0x20 + extra + count * 0x38 + 32,
            'Unsupported CNMT application layout.')
    require(fmt.sha(cnmt[:-32]) == cnmt[-32:], 'CNMT hash mismatch.')
    records = {}
    for i in range(count):
        at = 0x20 + extra + i * 0x38
        digest = bytes(cnmt[at:at+32])
        name = bytes(cnmt[at+32:at+48]).hex() + '.nca'
        size = int.from_bytes(cnmt[at+48:at+53], 'little')
        kind = cnmt[at+54]
        require(kind in (1, 3) and kind not in records, 'Unexpected CNMT content record.')
        entry = program if kind == 1 else control
        require(name == entry[0] and digest[:16].hex() == name[:32] and size == len(entry[1]),
                'CNMT content record mismatch.')
        if kind == 3:
            require(vf.digest(entry[1]) == digest, 'CNMT Control NCA hash mismatch.')
        records[kind] = (at, digest)
    return tid, version, program, control, cnmt_name, cnmt, records


def inspect_nsp(path, cancel=None):
    """Inspect metadata only; the full Program NCA hash is checked during copying."""
    with _source(Path(path).absolute(), cancel) as (source, root):
        tid, version, *_ = _layout(root)
        source.validate()
        return {'packages_info': [{'index': 0, 'title_id': f'{tid:016X}', 'kind': 'base',
                                  'version': version, 'files': 3}],
                'validation': 'Plaintext application index; Program NCA hash checked during replacement.'}


def _validate_artwork(data):
    require(isinstance(data, bytes) and 0 < len(data) <= 1024 * 1024, 'Choose valid JPEG artwork.')
    with Image.open(io.BytesIO(data)) as image:
        require(image.format == 'JPEG' and image.size == (256, 256) and image.mode == 'RGB',
                'Artwork must be a 256 × 256 RGB JPEG.')
        image.load()


def _control_blob(control, artwork, tid, storage=None, metadata=None):
    directories = set()
    files = vf.romfs_files(control[3][0][1], directories=directories)
    require('control.nacp' in files and len(files['control.nacp']) == 0x4000,
            'Expected a standard root control.nacp.')
    # A single selected cover is applied to the root and any ACD control sets.
    folders = {''}
    for name in files:
        if re.fullmatch(r'Acd_[0-9]+/control\.nacp', name):
            require(len(files[name]) == 0x4000, 'Invalid ACD control.nacp.')
            folders.add(name.rsplit('/', 1)[0] + '/')
    replaced = {}
    if artwork is not None:
        for folder in folders:
            replaced.update({folder + f'icon_{lang}.dat': artwork for lang in LANGUAGES})
            for name in files:
                if name.startswith(folder) and re.fullmatch(r'icon_[^/]+\.dat', name[len(folder):]):
                    replaced[name] = artwork
    icons = len(replaced)
    if storage is not None or metadata:
        # Only the application root NACP is edited; preserve ACD metadata.
        nacp = bytes(files['control.nacp'])
        if storage is not None:
            nacp = patch_storage(nacp, storage)
        if metadata:
            nacp = patch_metadata(nacp, metadata)
        replaced['control.nacp'] = nacp
    with tempfile.TemporaryDirectory(prefix='nsp-box-artwork-') as directory:
        stage = Path(directory)
        def target(name):
            parts = name.split('/')
            for part in parts:
                safe_name(part, windows=True)
            return stage.joinpath(*parts)
        for name in sorted(directories, key=lambda n: (n.count('/'), n)):
            if name:
                target(name).mkdir()
        for name in sorted(files.keys() | replaced.keys()):
            fmt.checkpoint()
            data = replaced[name] if name in replaced else bytes(files[name])
            with target(name).open('xb') as out:
                out.write(data)
        blob = fmt.nca([fmt.romfs_section(fmt.romfs(stage, []))], tid, 2, 0)
        # Materialize only the bounded Control NCA while temporary files exist.
        require(blob.size <= SMALL_NCA_LIMIT, 'Rebuilt Control NCA exceeds the 64 MiB limit.')
        return fmt.Blob(b''.join(blob.chunks())), icons


def inspect_storage(path, cancel=None):
    with _source(Path(path).absolute(), cancel) as (source, root):
        tid, version, _, control, *_ = _layout(root)
        files = vf.romfs_files(control[3][0][1])
        require('control.nacp' in files, 'Missing root control.nacp.')
        values = storage_values(bytes(files['control.nacp']))
        source.validate()
        return {'packages_info': [{'index': 0, 'title_id': f'{tid:016X}', 'kind': 'base',
                                   'version': version, 'files': 3}],
                'storage': values, 'validation': 'Control and Meta integrity checked.'}


def inspect_metadata(path, cancel=None):
    with _source(Path(path).absolute(), cancel) as (source, root):
        tid, version, _, control, *_ = _layout(root)
        files = vf.romfs_files(control[3][0][1])
        require('control.nacp' in files, 'Missing root control.nacp.')
        values = metadata_values(bytes(files['control.nacp']))
        source.validate()
        return {'packages_info': [{'index': 0, 'title_id': f'{tid:016X}', 'kind': 'base',
                                   'version': version, 'files': 3}],
                'metadata': values, 'title_version': version,
                'validation': 'Control and Meta integrity checked; Program hash checked during replacement.'}


def replace_metadata(path, output, overrides=None, artwork=None, title_version=None,
                     verify=True, notify=lambda *a: None, cancel=None, metrics=None):
    overrides = dict(overrides or {})
    validate_metadata(overrides)
    if title_version is not None:
        title_version = parse_title_version(title_version)
    require(bool(overrides) or artwork is not None or title_version is not None,
            'Choose at least one metadata change or artwork.')
    return _replace_control(path, output, artwork=artwork, metadata=overrides,
                            title_version=title_version, verify=verify, notify=notify,
                            cancel=cancel, metrics=metrics)


def replace_artwork(path, output, artwork, verify=True, notify=lambda *a: None, cancel=None, metrics=None):
    _validate_artwork(artwork)
    return _replace_control(path, output, artwork=artwork, verify=verify,
                            notify=notify, cancel=cancel, metrics=metrics)


def replace_storage(path, output, overrides, verify=True, notify=lambda *a: None, cancel=None, metrics=None):
    require(bool(overrides) and set(overrides) <= STORAGE_FIELDS.keys(),
            'Choose at least one recognized storage field.')
    overrides = {name: parse_storage_size(value) for name, value in overrides.items()}
    return _replace_control(path, output, storage=overrides, verify=verify,
                            notify=notify, cancel=cancel, metrics=metrics)


def _replace_control(path, output, artwork=None, storage=None, verify=True,
                     notify=lambda *a: None, cancel=None, metrics=None,
                     metadata=None, title_version=None):
    """Create a new NSP, preserving the original and the complete Program NCA."""
    path, output = Path(path).absolute(), Path(output).absolute()
    require(path.suffix.lower() == output.suffix.lower() == '.nsp', 'Choose NSP input and output files.')
    require(path.resolve() != output.resolve(), 'Input and output must differ.')
    require(not os.path.lexists(output), 'Output already exists; choose a new path.')
    if artwork is not None:
        _validate_artwork(artwork)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.parent / (output.name + '.' + uuid.uuid4().hex + '.partial')
    created = False
    try:
        with _source(path, cancel) as (source, root):
            notify('Checking Control and Meta NCAs', 1)
            tid, version, program, control, cnmt_name, cnmt, records = _layout(root)
            if artwork is None and storage is None and not metadata:
                new_control, icons = fmt.Blob(bytes(control[1])), 0
            else:
                new_control, icons = _control_blob(control, artwork, tid, storage, metadata)
            if title_version is not None:
                version = title_version
                struct.pack_into('<I', cnmt, 8, version)
            control_digest = new_control.digest()
            at = records[3][0]
            cnmt[at:at+53] = control_digest + control_digest[:16] + fmt.cnmt_size_field(new_control.size)
            # Preserve the original ContentAttributes, ContentType and IdOffset.
            cnmt[-32:] = fmt.sha(cnmt[:-32])
            new_meta = fmt.nca([fmt.pfs_section(fmt.filesystem([(cnmt_name, bytes(cnmt))]))], tid, 1, 0)
            meta_digest = new_meta.digest()
            entries = [(program[0], fmt.Blob(len(program[1]))),
                       (control_digest[:16].hex() + '.nca', new_control),
                       (meta_digest[:16].hex() + '.cnmt.nca', new_meta)]
            layout = fmt.package(entries)
            expected = {entries[0][0]: records[1][1], entries[1][0]: control_digest,
                        entries[2][0]: meta_digest}
            from nup_tools import StageRate
            rate = StageRate(metrics)
            import shutil
            require(shutil.disk_usage(output.parent).free >= layout.size, 'Not enough free disk space for the new NSP.')
            with temporary.open('xb') as out:
                created = True
                for data, size in layout.parts[:2]:
                    out.write(data)
                region = program[1]
                hasher = hashlib.sha256()
                stage = 'Copying unchanged Program NCA'
                notify(stage, 5)
                for start in range(0, len(region), CHUNK):
                    check(cancel)
                    data = region.read(start, min(CHUNK, len(region)-start))
                    out.write(data)
                    hasher.update(data)
                    done = start + len(data)
                    rate.update(stage, done, len(region))
                    notify(stage, 5 + 80 * done / len(region))
                require(hasher.digest() == records[1][1], 'Program NCA hash mismatch.')
                out.write(bytes(fmt.align(len(region), 16) - len(region)))
                for blob in (new_control, new_meta):
                    for data in blob.pad(16).chunks(CHUNK):
                        out.write(data)
                require(out.tell() == layout.size, 'Output NSP size mismatch.')
                out.flush()
                os.fsync(out.fileno())
            source.validate()
            if verify:
                notify('Verifying new NSP', 86)
                with temporary.open('rb') as out, mmap.mmap(out.fileno(), 0, access=mmap.ACCESS_READ) as mapping:
                    new_root = vf.Region(mapping)
                    _layout(new_root)
                    contents = vf.partition(new_root)
                    require(set(contents) == set(expected), 'Output NCA set mismatch.')
                    for name, region in contents.items():
                        check(cancel)
                        digest, _ = vf.verified_nca(region)
                        require(digest == expected[name], 'Output NCA hash mismatch.')
            source.validate()
            check(cancel)
            commit_file(temporary, output)
            created = False
            notify('NSP metadata updated' if metadata is not None or storage is not None else 'Artwork replaced', 100)
            return {'output': str(output), 'size': layout.size, 'verified': bool(verify),
                    **({'storage_overrides': storage} if storage is not None else {}),
                    **({'icons_replaced': icons} if artwork is not None else {}),
                    **({'metadata_overrides': metadata, 'title_version': version} if metadata is not None else {}),
                    'title_id': f'{tid:016X}', 'version': version,
                    'validation': 'Program NCA preserved byte-for-byte; Control and Meta integrity maintained.'}
    except (AssertionError, IndexError, KeyError, struct.error, StopIteration, RecursionError) as error:
        raise ValueError('Malformed or unsupported plaintext NSP: ' + str(error)) from error
    finally:
        if created:
            temporary.unlink(missing_ok=True)
